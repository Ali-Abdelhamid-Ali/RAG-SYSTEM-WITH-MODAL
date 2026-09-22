import modal

from .GPU import gpu_function

app = modal.App("inference")


@gpu_function(app)
def predict(x):
    return x


@gpu_function(app, preset="dev")
def train(x):
    return x


@gpu_function(app, preset="dev")
def predict_urgent(x):
    return x