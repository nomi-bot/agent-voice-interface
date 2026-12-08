import tempfile
import unittest
from pathlib import Path

import httpx

from avi.agents.hermes import HermesError, HermesExecutionContext, HermesTask
from avi.agents.hermes_http import HermesHttpTransport
from avi.core.durable_auth import AccessDenied, LoopbackCredentials, RunPermission
from avi.core.durable_runtime import DurableRuntime
from avi.main import app
from avi.pairing import Pairing, create_code

ORIGIN = "http://127.0.0.1:8000"


class TrustTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_use_origin_expiry_and_revoke(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        now = [10]
        creds = LoopbackCredentials(clock=lambda: now[0])
        pairing = Pairing(directory, creds, 120)
        app.state.pairing = pairing
        self.addCleanup(delattr, app.state, "pairing")
        runtime = DurableRuntime(creds, None, None, None, frozenset())
        manual = creds.authenticate(creds.issue("operator", set(RunPermission)))
        self.assertFalse(runtime.approve_voice(manual, "new task"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
            code = create_code(directory)
            headers = {"Origin": "http://localhost:8000", "X-AVI-Pair": code}
            self.assertEqual((await c.post("/voice/pair", headers=headers)).status_code, 403)
            headers["Origin"] = ORIGIN
            self.assertEqual((await c.post("/voice/pair", headers={**headers, "Host":"evil.test"})).status_code, 403)
            res = await c.post("/voice/pair", headers=headers)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers["cache-control"], "no-store")
            self.assertEqual((await c.post("/voice/pair", headers=headers)).status_code, 403)
            token = res.json()["token"]
            handle = creds.authenticate(token)
            self.assertTrue(runtime.approve_voice(handle, "请写一首诗"))
            self.assertFalse(runtime.approve_query(handle, "请写一首诗"))
            with self.assertRaises(AccessDenied):
                creds.require(handle, RunPermission.CANCEL)
            result = await c.post("/voice/unpair", headers={"Origin":ORIGIN,"X-AVI-Pair":token})
            self.assertEqual(result.status_code, 204)
            with self.assertRaises(AccessDenied):
                runtime.approve_voice(handle, "another")
            new = creds.authenticate(pairing.redeem(create_code(directory)))
            now[0] += 121
            with self.assertRaises(AccessDenied):
                runtime.approve_voice(new, "another")

    async def test_text_only_rechecks_live_policy_and_config(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = directory / "config.yaml"
        profile.write_text("platform_toolsets: {api_server: []}")
        tools = [{"name": name, "enabled": False} for name in ("terminal","file","web","code_execution")]
        posts = []
        def respond(req):
            if req.url.path == "/v1/toolsets":
                return httpx.Response(200, json={"platform":"api_server","object":"list","data":tools})
            posts.append(req.url.path)
            return httpx.Response(202,json={"run_id":"run_"+"a"*32,"status":"started"})
        client = HermesHttpTransport("http://127.0.0.1:18642","test",transport=httpx.MockTransport(respond),
                                     text_profile=profile)
        self.addAsyncCleanup(client.close)
        async def send():
            return await client.submit(HermesTask("read_only",{"query":"任意文字"}),HermesExecutionContext("alice"),"abc")
        await send()
        tools[0]["enabled"] = True
        with self.assertRaises(HermesError):
            await send()
        tools[0]["enabled"] = False
        profile.write_text("platform_toolsets: {api_server: []}\nmcp_servers: {example: {}}")
        with self.assertRaises(HermesError):
            await send()
        profile.write_text("platform_toolsets: {api_server: []}")
        tools.clear()
        with self.assertRaises(HermesError):
            await send()
        self.assertEqual(posts, ["/v1/runs"])
