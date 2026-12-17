import os, base64
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()
OpenAI.api_key = os.getenv('OPENAI_API_KEY')

client = OpenAI()

# . venv2024/bin/activate

response = client.images.generate(
  model="gpt-image-2",
    prompt="""A warewolf version of Santa Claus is handing out eyeballs to little children who are running in fear. Some kids have gotten the presents and the eyeballs have attached to their heads. He's dropping presents off at their houses, where one house looks haunted and dilapidated. As a scene made of legos.""",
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
