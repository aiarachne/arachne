import os, base64
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()
OpenAI.api_key = os.getenv('OPENAI_API_KEY')

client = OpenAI()

# . venv2024/bin/activate

response = client.images.generate(
  model="gpt-image-2",
    prompt="""At a birthday party there's a cake but the frosting is made of blood and guts and piece of heart. A pile of presents looks like its been rotting and covered by dust and mold and cobwebs for a hundred years. The people at the party are video game characters, but their faces and bodies and weapons are all warmped to be creepy and strange. As a scene made of legos.""",
  size="1024x1024",
  quality="medium",
  n=1,
)

""


ii = 1
while os.path.exists("image" + str(ii) + ".png"):
    ii += 1
with open("image" + str(ii) + ".png", "wb") as f:
    f.write(base64.b64decode(response.data[0].b64_json))
