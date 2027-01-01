"""Offline regression for e-bloc persons flow; never sends HTTP."""
import ast
import asyncio
import re
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "custom_components" / "utilitati_romania" / "furnizori" / "ebloc.py")
if not SOURCE.exists():
    SOURCE = ROOT / "beta" / "furnizori" / "ebloc.py"

def load_client():
    tree = ast.parse(SOURCE.read_text())
    names = {"EroareApiEbloc", "EroareAutentificareEbloc", "CodEblocNecesar",
             "EroareConectareEbloc", "EroareRaspunsEbloc", "_extrage_token_csrf", "_bool_sigur"}
    nodes = [node for node in tree.body if getattr(node, "name", None) in names]
    client = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ClientApiEbloc")
    client.body = [n for n in client.body if getattr(n, "name", None) in
                   {"_pregateste_numar_persoane", "async_seteaza_numar_persoane"}]
    nodes.append(client)
    ctx = {"asyncio": asyncio, "re": re, "time": time, "Any": object, "URL_EBLOC": "https://www.e-bloc.ro"}
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(SOURCE), "exec"), ctx)
    return ctx

CTX = load_client()
TOKEN = "a" * 32

class PersonsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = CTX["ClientApiEbloc"]()
        self.client._blocare_operatii = asyncio.Lock()
        self.client._pagina_web = AsyncMock(return_value=f"var gCSRF = '{TOKEN}';")
        self.info = {"right_edit_pers": "1", "nr_pers_set_luna_min": "2026-12",
                     "aDeclaratii": [{"luna": "2026-12", "lock": "0"}]}
        async def context(endpoint, params, **kwargs):
            if endpoint == "AjaxGetHomeAp.php":
                return [{"id_ap": "42", "status": "ok"}]
            return [self.info]
        self.client._citeste_context_index = AsyncMock(side_effect=context)
        self.client._cerere_web_text = AsyncMock(return_value="ok")
        self.client._reautentifica_portal = AsyncMock()

    async def send(self):
        return await self.client.async_seteaza_numar_persoane("11", "42", "2026-12", 1)

    async def test_success_csrf_and_text(self):
        self.assertEqual(await self.send(), {"status": "ok"})
        args, kwargs = self.client._cerere_web_text.await_args
        self.assertEqual(args, ("AjaxSetNrPers.php", {"pIdAsoc": "11", "pIdAp": "42",
                                                     "pLuna": "2026-12", "pNrPers": 1, "pCSRF": TOKEN}))
        self.assertIn("page=19", kwargs["referer"])
        self.client._reautentifica_portal.assert_not_awaited()

    async def test_retry_explicit_refusal_uses_new_csrf(self):
        self.client._cerere_web_text.side_effect = [CTX["EroareAutentificareEbloc"]("nologin"), "ok"]
        self.client._pagina_web.side_effect = [f"var gCSRF = '{TOKEN}';", "var gCSRF = '" + "b"*32 + "';"]
        self.assertEqual(await self.send(), {"status": "ok"})
        self.client._reautentifica_portal.assert_awaited_once_with(sterge_cookie=False)
        self.assertEqual(self.client._cerere_web_text.await_count, 2)
        self.assertEqual(self.client._cerere_web_text.await_args.args[1]["pCSRF"], "b"*32)

    async def test_second_refusal_stops(self):
        self.client._cerere_web_text.side_effect = CTX["EroareAutentificareEbloc"]("nologin")
        with self.assertRaises(CTX["EroareAutentificareEbloc"]): await self.send()
        self.assertEqual(self.client._cerere_web_text.await_count, 2)
        self.client._reautentifica_portal.assert_awaited_once()

    async def test_2fa_stops(self):
        self.client._pagina_web.side_effect = CTX["CodEblocNecesar"]()
        with self.assertRaises(CTX["CodEblocNecesar"]): await self.send()
        self.client._cerere_web_text.assert_not_awaited()
        self.client._reautentifica_portal.assert_not_awaited()

    async def test_timeout_not_retried(self):
        self.client._cerere_web_text.side_effect = CTX["EroareConectareEbloc"]("timeout")
        with self.assertRaises(CTX["EroareConectareEbloc"]): await self.send()
        self.client._cerere_web_text.assert_awaited_once()
        self.client._reautentifica_portal.assert_not_awaited()

    async def test_readonly_and_unknown_response(self):
        for response in ("readonly", "nok", "unexpected"):
            self.client._cerere_web_text.return_value = response
            with self.assertRaises(CTX["EroareRaspunsEbloc"]): await self.send()
        self.assertEqual(self.client._cerere_web_text.await_count, 3)
        self.client._reautentifica_portal.assert_not_awaited()

    async def test_permission_month_lock_and_missing_token(self):
        for change in ({"right_edit_pers": "0"}, {"nr_pers_set_luna_min": "2027-01"},
                       {"aDeclaratii": [{"luna": "2026-12", "lock": "1"}]}):
            old = self.info.copy()
            self.info.update(change)
            with self.assertRaises(CTX["EroareRaspunsEbloc"]): await self.send()
            self.info = old
        self.client._pagina_web.return_value = "no token"
        with self.assertRaises(CTX["EroareRaspunsEbloc"]): await self.send()
        self.client._cerere_web_text.assert_not_awaited()

    async def test_wrong_apartment(self):
        self.client._citeste_context_index.side_effect = None
        self.client._citeste_context_index.return_value = [{"id_ap": "43"}]
        with self.assertRaises(CTX["EroareRaspunsEbloc"]): await self.send()
        self.client._cerere_web_text.assert_not_awaited()
