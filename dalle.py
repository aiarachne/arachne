import os, base64
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()
OpenAI.api_key = os.getenv('OPENAI_API_KEY')

client = OpenAI()

# . venv2024/bin/activate

response = client.images.generate(
  model="gpt-image-2",
    prompt="""A nightmare doctor's office, with an evil doctor replacing each part of his patients' bodies with other gruesome animals. All of the tools look like torture implements. As a scene made from legos.""",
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
