from fastapi import FastAPI

from todo.store import TODOS

api = FastAPI(title="Todo")


@api.get("/")
def home():
    return {"message": "hello from fastapi", "todos": len(TODOS)}
