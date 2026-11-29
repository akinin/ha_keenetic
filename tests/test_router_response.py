"""Exercise router setup without requiring Home Assistant or aiohttp in CI."""

import ast
import asyncio
import json
import logging
from hashlib import md5, sha256
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


def load_router():
    path = (
        Path(__file__).resolve().parents[1]
        / "custom_components" / "ha_keenetic" / "keenetic.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = [
        node for node in tree.body
        if (isinstance(node, ast.ImportFrom) and node.module == "__future__")
        or (isinstance(node, ast.ClassDef) and node.name in {"Router", "KeeneticResponseError"})
    ]
    namespace = {
        "_LOGGER": logging.getLogger(__name__),
        "aiohttp": SimpleNamespace(ClientError=Exception),
        "asyncio": asyncio,
        "md5": md5,
        "sha256": sha256,
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace["Router"], namespace["KeeneticResponseError"]


Router, KeeneticResponseError = load_router()


class Response:
    def __init__(self, status=200, content_type=None, body="", *, headers=None):
        self.status = status
        self.headers = dict(headers or {})
        if content_type is not None:
            self.headers["Content-Type"] = content_type
        self.content_type = (content_type or "application/octet-stream").split(";")[0]
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def json(self):
        return json.loads(self.body)

    async def text(self):
        return self.body


class RouterResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_bad_identification_response_reports_http_metadata(self):
        for response, content_type in (
            (Response(200, "text/html; charset=utf-8", "private body"), "text/html; charset=utf-8"),
            (Response(403, "application/json", '{"mac":"private body"}'), "application/json"),
            (Response(200, body="private body"), "<missing>"),
            (Response(200, "application/json", "private body"), "application/json"),
            (Response(200, "application/json", "[]"), "application/json"),
        ):
            with self.subTest(status=response.status, content_type=content_type):
                session = SimpleNamespace(request=Mock(side_effect=[Response(), Response(), response]))
                router = Router(session, host="http://router")

                with self.assertRaises(KeeneticResponseError) as error:
                    await router.async_setup_obj()

                message = str(error.exception)
                self.assertIn("GET /rci/show/identification", message)
                self.assertIn(f"HTTP {response.status}, Content-Type: {content_type}", message)
                self.assertNotIn("private body", message)
                self.assertIsNone(error.exception.__context__)

    async def test_challenge_login_and_normal_setup(self):
        responses = [
            Response(401, headers={"X-NDM-Realm": "realm", "X-NDM-Challenge": "challenge"}),
            Response(),
        ]
        for payload in (
            {"mac": "00:11:22:33:44:55", "serial": "serial"},
            {"model": "Keenetic Giga", "hw_id": "KN-1011", "device": "Giga"},
            {"hostname": "router"},
            {},
            {"active": "router"},
            {},
        ):
            responses.extend([Response(), Response(200, "application/json", json.dumps(payload))])
        session = SimpleNamespace(request=Mock(side_effect=responses))
        router = Router(session, username="admin", password="secret", host="http://router")

        self.assertTrue(await router.async_setup_obj())

        self.assertEqual(router.mac, "00:11:22:33:44:55")
        self.assertEqual(router.serial_number, "serial")
        self.assertEqual(router.model, "Keenetic Giga")
        self.assertEqual(router.hw_type, "router")
        self.assertEqual(session.request.call_count, len(responses))
        auth_request = session.request.call_args_list[1].kwargs
        expected_hash = sha256(b"challenge" + md5(b"admin:realm:secret").hexdigest().encode()).hexdigest()
        self.assertEqual(auth_request["method"], "post")
        self.assertEqual(auth_request["url"], "http://router:80/auth")
        self.assertEqual(auth_request["json"], {"login": "admin", "password": expected_hash})
