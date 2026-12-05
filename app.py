from flask import Flask, render_template, request, Response, jsonify, abort, Blueprint, current_app

import os, pickle, subprocess, time, random, glob, json, base64
import hashlib, hmac
from pathlib import Path
import regex as re
from bs4 import BeautifulSoup
from datetime import datetime, timedelta
from openai import OpenAI
from dotenv import load_dotenv
import numpy as np
from pypdf import PdfReader

from chatwrap import chatlog, streaming
import memory
import memory.default, memory.integration_short_term
import utils
from utils import fillin_training_end, chat_tokens, chat_tokens_each, chat_tokens_one

from voice_ui import create_voice_blueprint

ai2user_bp = Blueprint("ai2user", __name__)

ALLOWED_AI_USERS = {"jar", "austin", "johanna"}
MAX_NOTICE_BYTES = 16 * 1024

app = Flask(__name__)
app.register_blueprint(
    create_voice_blueprint(system_message=utils.get_default_system_message()))
app.register_blueprint(ai2user_bp)

load_dotenv()
client = OpenAI(api_key=os.getenv('OPENAI_API_KEY'))

user_id = "jar"

environment = os.environ.get("ARACHNE_ENV")
if environment not in {"local", "production"}:
    raise RuntimeError(
        "ARACHNE_ENV must be explicitly set to 'local' or 'production'"
    )

app.config.update(
    SECRET_KEY=os.environ["SECRET_KEY"],
    SESSION_COOKIE_SECURE=environment == "production",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)


@app.route('/', methods=['GET', 'POST'])
def index():
    if request.headers['Host'] == 'coupling.existencia.org':
        return render_template('custom.html', title="Coupling Human to Natural Systems",
                               welcome="Welcome to your virtual teaching assistant. What can I help you with?",
                               log_filename=utils.get_log_filename('coupling'), system="coupling", logofile="coupling.png")
    elif request.headers['Host'] == 'ccecon.existencia.org':
        return render_template('custom-menued.html', title="Climate Change Economics",
                               welcome="Welcome to your virtual teaching assistant. What can I help you with?",
                               log_filename=utils.get_log_filename('ccecon'), system="ccecon", logofile="ccecon.png", menu_html=get_menu())
    else:
        load_filename = request.args.get('load')
        if load_filename:
            pastmessages = chatlog.load_log(utils.get_default_system_message(), glob.glob('logs/log_' + load_filename.replace(' ', '_').replace(':', '-') + "*.log")[0])
            print(pastmessages)
            return render_template('index.html', log_filename=utils.get_log_filename(), menu_html=get_menu(),
                                   pastmessages=pastmessages)
        else:
            return render_template('index.html', log_filename=utils.get_log_filename(), menu_html=get_menu())
 
@app.route('/stop-stream', methods=['POST'])
def stop_stream():
    streaming.break_streaming = True
    return {"status": "success", "message": "Streaming stopped"}

@app.route('/completion', methods=['GET', 'POST'])
def completion():
    if request.method == "POST":
        return Response(completion_api(), mimetype='text/event-stream')
    else:
        return Response(None, mimetype='text/event-stream')
        
def completion_api(custom_system=None, custom_model=None, custom_context=""):
    data = request.form

    print("Collecting conversation...")

    input_text = data['input_text']
    
    soup = BeautifulSoup(data['past_messages'], 'html.parser')
    past_messages = []
    for div in soup.find_all('div'):
        if div['class'][0] == 'usermessage':
            past_messages.append({"role": "user", "content": div.text.strip()})
        elif div['class'][0] == 'appmessage':
            past_messages.append({"role": "assistant", "content": div.text.strip()})
    ## Drop the last message from the user (added later)
    if past_messages[-1]['role'] == 'user':
        if input_text.strip() == '':
            input_text = past_messages[-1]['content']
        past_messages = past_messages[:-1]

    print(past_messages)
        
    if custom_model is None:
        custom_model = data.get('model', None)
        
    myuser_id = user_id
    if not past_messages:
        if data.get('preamble', 'none') == 'none':
            preamble = ""
        else:
            if data.get('context', '') != '' and os.path.exists('prompts/' + data['preamble'] + '-context.md'):
                preamble = open('prompts/' + data['preamble'] + '-context.md', 'r').read()
                preamble = preamble.replace("[CONTEXT]", data.get('context', ''))
            elif os.path.exists('prompts/' + data['preamble'] + '.md'):
                preamble = open('prompts/' + data['preamble'] + '.md', 'r').read()
                if preamble[:6] == 'user: ':
                    parts = preamble.split('\n', 1)
                    myuser_id = parts[0].split(' ')[1]
                    preamble = parts[1]
            else:
                myuser_id = data['preamble']
                print(f"Loading memory {myuser_id}")
                preamble = ""
                
        input_text = preamble + input_text

    if custom_context:
        history_text = custom_context
    else:
        history_text = data.get('history', '')

    return streaming.stream_events(input_text, past_messages, data['log_filename'], history_text,
                                   custom_system=custom_system, custom_model=custom_model,
                                   user_id=myuser_id)

## Custom AIs

@app.route('/completion_custom', methods=['GET', 'POST'])
def completion_custom():
    if request.method == "POST":
        custom_system = open('prompts/' + request.form['system'] + '.md', 'r').read()
        custom_context = ""
        if request.form.get('menu-option'):
            if request.headers['Host'] == 'ccecon.existencia.org':
                with open(os.path.join('ccecon', request.form.get('menu-option')), 'r') as fp:
                    custom_context = "The question below may pertain to the following material from the course:\n===\n" + fp.read() + "\n===\n"
        return Response(completion_api(custom_system, "cheap", custom_context=custom_context), mimetype='text/event-stream')
    else:
        return Response(None, mimetype='text/event-stream')

## Log Management

@app.route('/get-logs',  methods=['GET', 'POST'])
def get_logs():
    if request.method == "POST":
        query = request.form['query']
        results = utils.get_logs_raw(query)
        lines = [result['path'][9:19] + ' ' + result['path'][20:28].replace('-', ':') + ': ' + result['line'] for result in results]
    else:
        results = utils.get_logs_raw()
        lines = [result['line'] for result in results]
        
    ## Replace lines with titles, where available
    if os.path.exists("database/logs/titles.pkl"):
        with open("database/logs/titles.pkl", 'rb') as fp:
            titles = pickle.load(fp)
    else:
        titles = {}
        
    items = []
    for line in lines:
        chunks = line.split(': ', maxsplit=1)
        message = chunks[1]
        if chunks[0] in titles:
            message = titles[chunks[0]]
        items.append({'date': chunks[0].split(' ')[0], 'message': message, 'filename': chunks[0]})
        
    return render_template('history.html', items=items)

@app.route('/window_closed', methods=['POST'])
def window_closed():
    if request.remote_addr == '127.0.0.1':
        subprocess.Popen(["python", "makelog.py"])
    return '', 200  # Respond with success status

## Other Interfaces

@app.route('/notes', methods=['GET'])
def notes():
    return render_template('notes.html', log_filename=utils.get_log_filename())

@app.route('/save_notes', methods=['POST'])
def save_notes():
    data = request.form
    with open(os.path.join("logs", data['log_filename']), 'w') as fp:
        fp.write("**NOTE**:\n")
        fp.write("> " + data['transcript'])
    return '', 200  # Respond with success status

@app.route('/completion_audio', methods=['GET', 'POST'])
def completion_audio():
    if request.method == "POST":
        return Response(completion_api(custom_system=utils.get_default_system_message().replace("Your answer will be rendered as Markdown.", "You are interacting through a speech-to-text and text-to-speech system, which does not handle Markdown. There may be speech misinterpretations in the input text.")), mimetype='text/event-stream')
    else:
        return Response(None, mimetype='text/event-stream')

@app.route('/reader', methods=['GET'])
def reader():
    metadocs = load_document_metadata('readdocs')
    return render_template('reader.html', log_filename=utils.get_log_filename(), metadocs=metadocs)

def log_summary(prompt, response, log_filename):
    new_messages = [{ "role": "user",
                      "content": prompt + "Please write this in a stream appropriate for a text-to-speech reader." },
                    { "role": "assistant",
                      "content": response }]
    if not os.path.exists(os.path.join("logs", log_filename)):
        chatlog.save_log(os.path.join("logs", log_filename), new_messages)
        return

    ## Summarize the previous page
    messages = chatlog.load_log(utils.get_default_system_message(), os.path.join("logs", log_filename))
    # Collect all notes after the page
    notes = []
    while len(messages) > 0 and messages[-1]['role'] == 'user':
        notes.insert(0, messages[-1])
        messages = messages[:-1]

    completion = client.chat.completions.create(
        model="gpt-5.6-luna",
        messages=messages + [
            { "role": "user",
              "content": "Now, please provide a short summary of the previous page. Include this in a block as follows: ```[summary here]```." }])
    matches = re.findall(r'```(.*?)```', completion.choices[0].message.content, re.DOTALL)
    
    if len(matches) == 0:
        summary = completion.choices[0].message.content
    else:
        summary = matches[0]

    past_messages = messages[:-2]
    if past_messages:
        past_messages.append({'role': "user", 'content': "Summarize the next page."})
    else:
        past_messages.append({'role': "user", 'content': "Summarize the first page."})
        
    past_messages.append({'role': "assistant", 'content': summary})
    
    chatlog.save_log(os.path.join("logs", log_filename), past_messages + notes + new_messages)

def load_reader_metadata(document, default_log_filename):
    metadatapath = document.replace('.pdf', '.json')
    if os.path.exists(metadatapath):
        with open(metadatapath, 'r') as fp:
            return json.load(fp)
    else:
        return {'log-filename': default_log_filename}
    
@app.route('/completion_reader', methods=['GET', 'POST'])
def completion_reader():
    if request.method == "POST":
        try:
            data = request.form

            log_filename = data["log_filename"]

            if os.path.basename(log_filename) != log_filename:
                return "Invalid log filename.", 400

            metadata = load_reader_metadata(data['document'], data['log_filename'])
            metadatapath = data['document'].replace('.pdf', '.json')

            if 'page' in data:
                nextpage = int(data['page'])
            else:
                nextpage = metadata.get('next-page', 0) + 1
            metadata['next-page'] = nextpage
            with open(metadatapath, 'w') as fp:
                json.dump(metadata, fp, indent=4)
        except:
            return "Cannot load metadata."
            
        try:
            reader = PdfReader(data['document'])
            print(reader)

            page = reader.pages[nextpage - 1]
            text = page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False, layout_mode_strip_rotated=False)
        except:
            return "Cannot read PDF."
            
        try:
            ## Process images
            imagetexts = []
            for count, image_file_object in enumerate(page.images):
                if len(image_file_object.data) > 1024 * 1024 * 4:
                    detail = "low"
                else:
                    detail = "high"
                encoded = base64.b64encode(image_file_object.data).decode("utf-8")

                completion = client.chat.completions.create(
                    model="gpt-5.6-luna",
                    messages=[
                        { "role": "user",
                          "content": [
                              { "type": "text", "text": "Please describe this image in detail." },
                              { "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/jpeg;base64,{encoded}",
                                    "detail": detail
                                }}]}])

                imagetexts.append(completion.choices[0].message.content)
        except Exception as ex:
            print(ex)
            return "Cannot process images."

        try:
            if nextpage == 1:
                prompt = "Here is the first page of a PDF, in a text-based layout:\n===\n" + text + "\n===\n"
            else:
                prompt = f"Here is page {nextpage} of a PDF, in a text-based layout:\n===\n" + text + "\n===\n"
            if len(imagetexts) > 0:
                prompt += "In addition, the page has the following images, as described below:\n===\n" + "\n===\n".join(imagetexts) + "\n===\n"

            log_path = os.path.join("logs", log_filename)

            if os.path.exists(log_path):
                messages = chatlog.load_log(
                    utils.get_default_system_message(),
                    log_path,
                )
                history = messages[-2:]
            else:
                history = []

            strm = streaming.stream_text(prompt + "Please write this in a stream appropriate for a text-to-speech reader which does not handle symbols well (it names each one). Use only the provided text, and include everything except background images unless there are number-heavy tables, which you can summarize. Incorporate abbreviated footnote material into the text stream and specify references as Name et al. YYYY (for academic papers) or Report Title YYYY (for institution reports).", history, None, on_stream_end=lambda response: log_summary(prompt, response, log_filename), user_id=user_id)

            return Response(strm, mimetype='text/event-stream')
        except:
            return "Cannot create translation."
    else:
        return completion()

@app.route('/completion_reader_summary', methods=['POST'])
def completion_reader_summary():
    data = request.form

    log_filename = data["log_filename"]
    log_path = os.path.join("logs", log_filename)

    messages = chatlog.load_log(
        utils.get_default_system_message(),
        log_path,
    )

    metadata = load_reader_metadata(data['document'], data['log_filename'])

    strm = streaming.stream_text("Now, please provide a summary of the entire document to this point and any notes from me.", messages, None, user_id=user_id)

    return Response(strm, mimetype='text/event-stream')

@app.route('/reader_document', methods=['GET'])
def reader_document():
    metadata = load_reader_metadata(request.args.get('document'), request.args.get('log_filename'))

    pagenum = metadata.get('next-page', 0)
    reader = PdfReader(request.args.get('document'))
    
    return {"total": len(reader.pages), "nextpage": pagenum+1}

@app.route('/reader_note', methods=['POST'])
def reader_note():
    data = request.form
    log_filename = data["log_filename"]
    log_path = os.path.join("logs", log_filename)

    messages = chatlog.load_log(
        utils.get_default_system_message(),
        log_path,
    )

    metadata = load_reader_metadata(data['document'], data['log_filename'])

    chatlog.save_log(log_path, messages + [{'role': "user", 'content': data['input_text']}])

    return '', 200  # Respond with success status

## Hierarchical Memory

@app.route("/get_menu", methods=["GET"])
def get_menu():
    root = request.args.get('root')
    if request.headers['Host'] == 'ccecon.existencia.org':
        if root is None:
            items = [(entry, entry) for entry in os.listdir('ccecon')]
        else:
            # Check that this is a subdirectory of ccecon
            topdir = os.path.abspath('ccecon')
            askdir = os.path.abspath(os.path.join('ccecon', root))
            if os.path.commonprefix([topdir, askdir]) != topdir:
                items = []
            elif os.path.isdir(askdir):
                items = [(os.path.join(root, entry), entry) for entry in os.listdir(askdir)]
            else:
                items = []

        return render_template('menu-entry.html', items=items)
                
    if root is None:
        items = [("~/", "File System"), ("tikiwiki", "TikiWiki"), ("mediawiki", "MediaWiki"), ("planet", "Planet Content")]
    else:
        parts = root.split('::')
        if len(parts) == 2:
            root = parts[0]
            page = int(parts[1])
        else:
            page = 1
            
        if root == 'missing':
            items = []
        elif root[0] == "~":
            if os.path.isdir(os.path.expanduser(root)):
                try:
                    items = [(os.path.join(root, entry), entry) for entry in os.listdir(os.path.expanduser(root))]
                except:
                    items = []
            else:
                items = []
        else:
            items = [("missing", "Planet/Wiki content not implemented yet.")]

    if len(items) > 20 and page != 'all':
        items = items[((page-1)*19):(page*19 + 1)] + [(root + '::' + str(page + 1), 'More...')]

    return render_template('menu-entry.html', items=items)
    
## Other tools

@app.route('/get_ip', methods=["GET"])
def get_ip():
    return request.remote_addr

@app.route("/news", methods=["GET"])
def news():
    from knowledge import bulletin, news
    nowstr = request.args.get('date')
    if nowstr is not None:
        now = datetime.strptime(nowstr, "%Y-%m-%d")
    else:
        now = datetime.now()

    engine, items = bulletin.get_engine_items()

    while not os.path.exists(news.get_daily_filepath(now).replace('.pkl', '.log')):
        print("Nothing available for " + news.get_daily_filepath(now).replace('.pkl', ''))
        now -= timedelta(days=1)
    prev = now - timedelta(days=1)

    filepath = news.get_daily_filepath(now)
    with open(filepath.replace('.pkl', '-texts.pkl'), 'rb') as fp:
        texts = pickle.load(fp)
        
    messages = chatlog.load_log(utils.get_default_system_message(), filepath.replace('.pkl', '.log'))
    
    welcome = now.strftime('# Daily Bulletin: %Y-%m-%d') + prev.strftime(' (<a href="/news?date=%Y-%m-%d">Previous</a>)\n\n') + process_bulletin(messages[1]['content'], texts, lambda ids: bulletin.incremenet_uses(engine, items, ids, 1))

    return render_template('news.html', welcome=welcome, log_filename=filepath.replace('.pkl', '.log'))

@app.route("/news-now", methods=["GET"])
def news_now():
    print("Preparing memo...")
    from knowledge import bulletin
    
    engine, items = bulletin.get_engine_items()
    print("Retrieving items...")
    collect.collect_feeds(engine, items)

    print("Evaluating documents...")
    texts = bulletin.get_input_text(engine, items, 20)
    idtokens = dict(zip(texts.keys(), list(chat_tokens_each(texts.values()))))
    for id, tokens in idtokens.items():
        allowed_tokens = 100 + np.random.exponential(100)
        if tokens > allowed_tokens:
            texts[id] = texts[id][:int(len(texts[id]) * (allowed_tokens / tokens))]
    print(texts)
    for num in chat_tokens_each(texts.values()):
        print(num)
    
    prompt = open('prompts/news.md', 'r').read()
    prompt = prompt.replace("[CONTEXT]", "\n\n".join([f"ID: {ii}\n{text}" for ii, text in texts.items()]))

    log_filename = utils.get_log_filename('news')
    welcome = ""
    for content in streaming.stream_events(prompt, [], log_filename, user_id=user_id):
        welcome += content

    welcome2 = process_bulletin(welcome, texts, lambda ids: bulletin.incremenet_uses(engine, items, ids, 1))

    return render_template('news.html', welcome=welcome2, log_filename=log_filename)

@app.route("/news-nonet", methods=["GET"])
def news_nonet():
    from knowledge import bulletin

    engine, items = bulletin.get_engine_items()

    print("Evaluating documents...")
    texts = bulletin.get_input_text(engine, items, 20)

    welcome = "# Daily Memo"
    for ii, text in texts.items():
        welcome += "\n - " + generate_news_links(ii, texts)
        entries = text.split('\n')
        welcome += "\n - " + "\n - ".join(entries[2:])

    bulletin.incremenet_uses(engine, items, texts.keys(), 1 / 3. - 0.1)
        
    log_filename = utils.get_log_filename('news')
    return render_template('news.html', welcome=welcome, log_filename=log_filename)

def process_bulletin(welcome, texts, handle_ids):
    # Look for numbers in brackets
    pattern = re.compile(r'\[(\d+)\]')
    ids = [int(match.group(1)) for match in pattern.finditer(welcome)]
    handle_ids(ids)
    return pattern.sub(lambda match: generate_news_links(int(match.group(1)), texts), welcome)

def generate_news_links(index, texts):
    entries = texts[index].split('\n')
    feed = entries[0][6:]
    url = entries[1][6:]
    pubtime = entries[2][len('Published at: '):]
    return render_template('news-link.html', feed=feed, url=url, pubtime=pubtime, link_id=index)

@app.route("/vote-updown", methods=["GET"])
def vote_updown():
    from knowledge import bulletin
    id = int(request.args.get('id'))
    prob = float(request.args.get('prob'))
    bulletin.vote_updown(id, prob)
    return "Success."

@app.post("/api/responses/<response_id>/vote")
def vote_response(response_id: str):
    body = request.get_json(silent=True) or {}
    value = body.get("value")

    if value not in ("up", "down"):
        return jsonify(error="value must be 'up' or 'down'"), 400

    record = streaming.environment.repository.get_response_record(response_id)
    if record is None:
        return jsonify(error="unknown response"), 404

    # Important in a multi-user application:
    # verify record.conversation_id belongs to the authenticated requester here.

    streaming.environment.vote(response_id, up=(value == "up"))
    return jsonify(ok=True, response_id=response_id, value=value)

@app.route("/checkupdate")
def checkupdate():
    deployment_id = Path("last_updated.txt").read_text().strip()
    return Response(deployment_id + "\n", mimetype="text/plain")

@ai2user_bp.post("/ai2user")
def ai2user():
    raw_body = request.get_data(cache=False)

    if len(raw_body) > MAX_NOTICE_BYTES + 2048:
        return jsonify(error="request too large"), 413

    supplied_signature = request.headers.get("X-Arachne-Signature", "")
    secret = current_app.config["AI2USER_HMAC_KEY"].encode("utf-8")
    expected_signature = hmac.new(
        secret, raw_body, hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(supplied_signature, expected_signature):
        return jsonify(error="unauthorized"), 401

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        notice_id = payload["notice_id"]
        username = payload["username"]
        text = payload["text"]
        created_at = datetime.fromisoformat(
            payload["created_at"].replace("Z", "+00:00")
        )
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return jsonify(error="invalid request"), 400

    if (
        not isinstance(notice_id, str)
        or not notice_id
        or len(notice_id) > 128
        or username not in ALLOWED_AI_USERS
        or not isinstance(text, str)
        or not text.strip()
        or len(text.encode("utf-8")) > MAX_NOTICE_BYTES
    ):
        return jsonify(error="invalid notice"), 400

    record = memory.models.MemoryRecord(
        memory_id="",
        user_id=username,
        kind="ai4user",
        content=text,
        summary=text[:400],
        created_at=created_at,
        source="autonomous_arachne",
        importance=0.6,
        confidence=0.8,
        tags=["for_user", "autonomous_arachne"],
        metadata={
            "notice_id": notice_id,
            "delivery_channel": "arachne_kernel",
            "received_at": datetime.utcnow().isoformat() + "Z",
        },
    )

    current_app.memory_store.add_memory(record)
    return jsonify(ok=True, memory_id=record.memory_id), 201

if __name__ == '__main__':
    app.run(debug=True)
    
