from pathlib import Path
from .long_term import LongTermMemory
from . import integration_long_term
from . import store_sqlalchemy, model_openai, index_whoosh
from autonomy.client import llm_call

def get_store(layer3_state, sqlfile="long_term.db"):
    db_path = (layer3_state / sqlfile).resolve()
    return store_sqlalchemy.SQLAlchemyMemoryStore.from_url(f"sqlite:///{db_path}")

class LLMCallWrapper:
    def single_prompt(self, prompt):
        messages = [{'role': 'system', 'content': "You are the memory backend for a helpful, super-intelligent autonomous AI, called 'Arachne'."},
                    {'role': 'user', 'content': prompt}]
        response = llm_call(messages, "memory")
        print(response['text'])
        return response['text']

def create_long_term(layer3_state, sqlfile="long_term.db", whooshfile="whoosh", store=None):
    sql_path = (layer3_state / sqlfile).resolve()
    whoosh_path = (layer3_state / whooshfile).resolve()
    
    if store is None:
        store = get_store(layer3_state, sqlfile)
    model = model_openai.OpenAIMemoryModel(LLMCallWrapper())
    index = index_whoosh.WhooshMemoryIndex(whoosh_path)
    return LongTermMemory(store, model, index)
