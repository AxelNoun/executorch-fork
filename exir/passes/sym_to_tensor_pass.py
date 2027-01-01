# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the BSD-style license found in the
# LICENSE file in the root directory of this source tree.

# pyre-strict

from typing import Union

import torch
from executorch.exir.pass_base import ExportPass, map_args, NodeMetadata, ProxyValue
from torch import SymBool, SymFloat, SymInt
from torch.utils._pytree import PyTree

_SMALL_INT_DTYPES = (torch.uint8, torch.int8, torch.int16)
_LOW_PRECISION_DTYPES = (torch.float16, torch.bfloat16)


class SymToTensorPass(ExportPass):
    """
    The dispatcher implicitly converts SymInt/SymFloats to tensors, but
    sometimes this doesn't comply with the operator's schema which ExecuTorch
    heavily relies on. So this pass inserts a
    torch.ops.aten.scalar_tensor.default operator before these SymInts are used
    so that it matches the schema of the operator.
    """

    # pyre-ignore
    def call_operator(self, op, args, kwargs, meta: NodeMetadata):  # noqa: C901
        tensors = [
            a.to_tensor()
            for a in (*args, *kwargs.values())
            if isinstance(a, ProxyValue) and a.is_tensor()
        ]
        has_float64_tensor = any(t.dtype == torch.float64 for t in tensors)
        # Unlike a symbolic scalar, a zero-dim tensor has the same weight in type
        # promotion as the other zero-dim tensors, so the exported dtype must be
        # restored.
        val = meta.data.get("val")
        zero_dim_dtype = None
        if isinstance(val, torch.Tensor) and all(t.dim() == 0 for t in tensors):
            zero_dim_dtype = val.dtype
        # Eager add and sub round the scalar to a low-precision dtype, mul and div do
        # not.
        round_scalar = op in (torch.ops.aten.add.Tensor, torch.ops.aten.sub.Tensor)
        coerced = False

        # pyre-ignore
        def is_sym(value, arg) -> bool:
            if isinstance(value, ProxyValue) and not value.is_tensor():
                if isinstance(arg.type, torch.TensorType) and type(value.data) in {
                    SymInt,
                    SymFloat,
                    SymBool,
                }:
                    return True
            return False

        def corresponding_dtype(
            symbol: Union[SymInt, SymFloat, SymBool]
        ) -> torch.dtype:
            if isinstance(symbol, SymInt):
                return torch.int32
            elif isinstance(symbol, SymFloat):
                # A float32 scalar would lose precision next to a float64 tensor.
                return torch.float64 if has_float64_tensor else torch.float32
            elif isinstance(symbol, SymBool):
                return torch.bool
            else:
                raise AssertionError(f"Unsupported data type: {type(symbol)}")

        def cast(value: ProxyValue, dtype: torch.dtype) -> ProxyValue:
            return self.call_operator(
                torch.ops.aten._to_copy.default, (value,), {"dtype": dtype}, meta
            )

        def try_coerce(value: PyTree, arg: torch.Argument) -> PyTree:
            nonlocal coerced
            if not is_sym(value, arg):
                return value
            coerced = True
            dtype = corresponding_dtype(value.data)
            tensor = self.call_operator(
                torch.ops.aten.scalar_tensor.default,
                (value,),
                {"dtype": dtype},
                meta,
            )
            # Cast instead of creating the tensor with this dtype, as scalar_tensor
            # fails for a value that does not fit and eager wraps it.
            if (dtype == torch.int32 and zero_dim_dtype in _SMALL_INT_DTYPES) or (
                dtype == torch.float32
                and zero_dim_dtype in _LOW_PRECISION_DTYPES
                and round_scalar
            ):
                tensor = cast(tensor, zero_dim_dtype)
            return tensor

        args, kwargs = map_args(op, try_coerce, args, kwargs)

        result = super().call_operator(op, args, kwargs, meta)
        if coerced and zero_dim_dtype and result.data.dtype != zero_dim_dtype:
            result = cast(result, zero_dim_dtype)
        return result
