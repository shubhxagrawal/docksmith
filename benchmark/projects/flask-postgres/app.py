import os

import psycopg2
from flask import Flask, jsonify

app = Flask(__name__)


@app.get("/")
def home():
    return jsonify(message="hello from flask-postgres", driver=psycopg2.__version__)


@app.get("/users")
def users():
    with psycopg2.connect(os.environ["DATABASE_URL"]) as connection, connection.cursor() as cursor:
        cursor.execute("select count(*) from users")
        return jsonify(users=cursor.fetchone()[0])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
