import cv2
import numpy as np
from flask import Flask, jsonify

app = Flask(__name__)


@app.get("/")
def home():
    image = np.zeros((64, 64, 3), dtype=np.uint8)
    small = cv2.resize(image, (8, 8))
    return jsonify(message="hello from opencv", shape=list(small.shape))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
