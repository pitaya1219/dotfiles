"""Quantize Kanaria's FP32 encoder to 4 bits: quantize-encoder.py SRC DST.

Run by shared/programs/mtg-minutes.nix at build time. Upstream ships FP32 and
INT8 only.
"""
import sys

import onnx
from onnxruntime.quantization.matmul_nbits_quantizer import MatMulNBitsQuantizer

src, dst = sys.argv[1:]
quantizer = MatMulNBitsQuantizer(
    onnx.load(src), bits=4, block_size=32, is_symmetric=False,
    accuracy_level=4,  # int8 activations
)
quantizer.process()
quantizer.model.save_model_to_file(dst, False)
