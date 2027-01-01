from .long_term import LongTermMemory
from . import integration_long_term
from . import store_sqlalchemy, model_openai, index_whoosh
from autonomy.client import llm_call

def get_store(sqlpath="sqlite:///memory/long_term.db"):
    return store_sqlalchemy.SQLAlchemyMemoryStore.from_url(sqlpath)

class LLMCallWrapper:
    def single_prompt(self, prompt):
        messages = [{'role': 'system', 'content': "You are the memory backend for a helpful, super-intelligent autonomous AI, called 'Arachne'."},
                    {'role': 'user', 'content': prompt}]
        response = llm_call(messages, "memory")
        print(response['text'])
        return response['text']

def create_long_term(sqlpath="sqlite:///memory/long_term.db", whooshpath="memory/whoosh", store=None):
    if store is None:
        store = get_store(sqlpath)
    model = model_openai.OpenAIMemoryModel(LLMCallWrapper())
    index = index_whoosh.WhooshMemoryIndex(whooshpath)
    return LongTermMemory(store, model, index)
