"""仅为构建时生成的 JS、CSS 选择压缩副本，保留 StaticFiles 的路径和缓存校验。"""

import re

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

_VARIANTS = {"br": ".br", "gzip": ".gz"}
_QUALITY = re.compile(r"q\s*=\s*(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)")


def _encodings(headers: Headers) -> list[str]:
    weights: dict[str, float] = {}
    for value in headers.getlist("accept-encoding"):
        for part in value.lower().split(","):
            name, separator, parameter = part.strip().partition(";")
            quality = _QUALITY.fullmatch(parameter.strip())
            weight = float(quality[1]) if quality else 0.0
            weights[name.strip()] = weight if separator else 1.0

    # 未显式指定 identity 时仅作为回退。Range 优先使用原文件的字节偏移。
    wildcard = weights.get("*", 0.0)
    choices = {key: weights.get(key, wildcard) for key in _VARIANTS}
    identity = weights.get("identity")
    fallback = identity is None and weights.get("*") != 0
    if "range" in headers and (identity or fallback):
        return ["identity"]
    if identity:
        choices["identity"] = identity
    ranked = sorted(choices, key=choices.__getitem__, reverse=True)
    return [key for key in ranked if choices[key]] + (["identity"] if fallback else [])


class FrontendAssets(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        if path.lower().endswith((".br", ".gz")):
            raise HTTPException(404)
        original = await super().get_response(path, scope)
        if not path.endswith((".js", ".css")):
            return original
        original.headers.add_vary_header("Accept-Encoding")
        for encoding in _encodings(Headers(scope=scope)):
            if encoding == "identity":
                return original
            try:
                result = await super().get_response(path + _VARIANTS[encoding], scope)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                continue
            result.headers.add_vary_header("Accept-Encoding")
            if result.status_code != 304:
                content_type = "text/css" if path.endswith(".css") else "text/javascript"
                result.headers["content-type"] = content_type + "; charset=utf-8"
                result.headers["content-encoding"] = encoding
            return result
        return Response(status_code=406, headers={"Vary": "Accept-Encoding"})
