import json
import math
import mmap
import os
import tempfile
from pathlib import Path


def prepare_mapped_graph(directory):
    """Build a small ONNX graph that refers to the original pinned weight file."""
    import onnx
    from onnx import external_data_helper, helper

    directory = Path(directory)
    original = directory / "model_quantized.onnx"
    graph = onnx.load_model(original, load_external_data=False)
    weights = []
    offset = 0
    with (
        original.open("rb") as source,
        mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data,
    ):
        for tensor in graph.graph.initializer:
            raw = tensor.raw_data
            if len(raw) < 65536:
                continue
            position = data.find(raw, offset)
            if position < 0:
                position = data.find(raw)
            if position < 0:
                raise ValueError("Initializer missing from the pinned model")
            dtype = helper.tensor_dtype_to_np_dtype(tensor.data_type)
            dims = list(tensor.dims)
            if dtype.itemsize * math.prod(dims) != len(raw):
                raise ValueError("Unsupported initializer layout")
            weights.append([tensor.name, dtype.str, dims, position])
            external_data_helper.set_external_data(
                tensor, original.name, offset=position, length=len(raw)
            )
            tensor.ClearField("raw_data")
            offset = position + len(raw)
    if not weights:
        raise ValueError("No mappable weight tensors")
    # The source graph is pinned and immutable. Publish its descriptor last.
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        tmp = Path(tmp)
        (tmp / "weights.json").write_text(json.dumps(weights), encoding="utf-8")
        (tmp / "mapped.onnx").write_bytes(graph.SerializeToString())
        os.replace(tmp / "weights.json", directory / "claim_weights.json")
        os.replace(tmp / "mapped.onnx", directory / "claim_mapped.onnx")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("model_directory", type=Path)
    prepare_mapped_graph(parser.parse_args().model_directory)
