"""Local multilingual premise/hypothesis classification for source-grounded claim review."""

from functools import lru_cache
import json
from pathlib import Path

MODEL = "Xenova/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7"
REVISION = "0864ced79bf1ef851bfaf9dd9de0aa54d735d9d0"


@lru_cache(maxsize=1)
def load_model(directory):
    from tokenizers import Tokenizer
    import onnxruntime as ort

    directory = Path(directory)
    labels = json.loads((directory / "config.json").read_text(encoding="utf-8"))[
        "id2label"
    ]
    labels = [labels[str(i)].lower() for i in range(len(labels))]
    if set(labels) != {"entailment", "neutral", "contradiction"}:
        raise ValueError("Unsupported NLI labels")
    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.no_truncation()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    options.add_session_config_entry("session.disable_prepacking", "1")
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    source = directory / "model_quantized.onnx"
    graph = directory / "claim_mapped.onnx"
    buffers = []
    if graph.is_file():
        import numpy as np

        # Keep the borrowed immutable arrays alive for the session lifetime.
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
        for name, dtype, shape, offset in json.loads(
            (directory / "claim_weights.json").read_text("utf-8")
        ):
            array = np.memmap(
                source, mode="r", dtype=dtype, shape=tuple(shape), offset=offset
            )
            value = ort.OrtValue.ortvalue_from_numpy(array)
            options.add_initializer(name, value)
            buffers.append((array, value))
    else:
        graph = source
    session = ort.InferenceSession(
        str(graph), options, providers=["CPUExecutionProvider"]
    )
    return tokenizer, session, labels, buffers


def predict(directory, claim, premises):
    import numpy as np

    tokenizer, session, labels, _buffers = load_model(directory)
    outputs = []
    for premise in premises:
        encoded = tokenizer.encode(premise, claim)
        if len(encoded.ids) > 384:
            outputs.append({"entailment": 0.0, "neutral": 1.0, "contradiction": 0.0})
            continue
        arrays = {
            "input_ids": encoded.ids,
            "attention_mask": encoded.attention_mask,
            "token_type_ids": encoded.type_ids,
        }
        inputs = {
            i.name: np.array([arrays[i.name]], dtype=np.int64)
            for i in session.get_inputs()
        }
        logits = session.run(None, inputs)[0][0]
        probabilities = np.exp(logits - logits.max())
        probabilities /= probabilities.sum()
        outputs.append(dict(zip(labels, map(float, probabilities))))
    return outputs


def install(root):
    """Stage the three pinned public artifacts and publish the complete model directory."""
    import shutil
    import tempfile
    import urllib.request

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    dest = root / ("claim-nli-" + REVISION)
    if dest.is_dir():
        return dest
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "model"
        stage.mkdir()
        for name in ("config.json", "tokenizer.json", "onnx/model_quantized.onnx"):
            url = (
                "https://huggingface.co/"
                + MODEL
                + "/resolve/"
                + REVISION
                + "/"
                + name
                + "?download=true"
            )
            request = urllib.request.Request(
                url, headers={"User-Agent": "ContextRail-model-installer"}
            )
            with (
                urllib.request.urlopen(request, timeout=90) as reader,
                (stage / Path(name).name).open("wb") as writer,
            ):
                shutil.copyfileobj(reader, writer)
                length = reader.headers.get("Content-Length")
                if length and writer.tell() != int(length):
                    raise OSError("Incomplete model download")
        try:
            stage.rename(dest)
        except FileExistsError:
            if not dest.is_dir():
                raise
    return dest


if __name__ == "__main__":
    import argparse

    cli = argparse.ArgumentParser()
    cli.add_argument("--install", type=Path, required=True, metavar="MODEL_CACHE")
    print(install(cli.parse_args().install))
