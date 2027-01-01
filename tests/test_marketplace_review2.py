"""Offline regression checks for the second review. No provider writes."""
import ast
import json
import re
import types
import unittest
from unittest.mock import AsyncMock, Mock

from test_marketplace_regressions import ROOT, selected


def method(path, cls, name, context):
    tree = ast.parse((ROOT / path).read_text())
    method_node = next(n for c in tree.body if isinstance(c, ast.ClassDef) and c.name == cls
                       for n in c.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[
        ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
        method_node], type_ignores=[])), path, "exec"), context)
    return context[name]


class Review2(unittest.IsolatedAsyncioTestCase):
    async def test_number_lookup_renamed_and_two_contracts(self):
        class HAError(Exception): pass
        ids = {"account_my_1": "number.renamed_by_user", "account_my_2": "number.same_street_2"}
        registry = types.SimpleNamespace(async_get_entity_id=lambda domain, platform, uid: ids.get(uid))
        states = {ids["account_my_1"]: types.SimpleNamespace(state="100"),
                  ids["account_my_2"]: types.SimpleNamespace(state="999")}
        hass = types.SimpleNamespace(states=states)
        ctx = selected("button.py", {"_number_entity_id", "_number_state"},
                       {"DOMENIU": "ur", "er": types.SimpleNamespace(async_get=lambda _: registry),
                        "HomeAssistantError": HAError})
        self.assertEqual(ctx["_number_state"](hass, "account_my_1").state, "100")
        self.assertEqual(ctx["_number_state"](hass, "account_my_2").state, "999")
        with self.assertRaises(HAError):
            ctx["_number_state"](hass, "missing_contract")

    async def test_myelectrica_migration_uses_device_and_preserves_entity_id(self):
        entry = types.SimpleNamespace(entry_id="entry", data={"furnizor":"myelectrica"})
        conturi = [types.SimpleNamespace(id_cont=i, nume="Same", adresa="Same") for i in ("1","2")]
        old = types.SimpleNamespace(domain="button", platform="ur", unique_id="entry_myelectrica_same_trimite_index",
                                    device_id="device2", entity_id="button.renamed")
        registry = types.SimpleNamespace(async_get_entity_id=Mock(return_value=None), async_update_entity=Mock())
        devices = types.SimpleNamespace(async_get=lambda _: types.SimpleNamespace(identifiers={("ur","entry_myelectrica_2")}))
        ctx = selected("__init__.py", {"_async_migrare_v3"}, {"DOMENIU":"ur","CONF_FURNIZOR":"furnizor",
            "er":types.SimpleNamespace(async_get=lambda _:registry, async_entries_for_config_entry=lambda *_:[old]),
            "dr":types.SimpleNamespace(async_get=lambda _:devices),
            "alias_loc_myelectrica":lambda *_:"same","slug_loc_myelectrica":lambda *_:"same","_LOGGER":Mock()})
        await ctx["_async_migrare_v3"](None, entry, types.SimpleNamespace(conturi=conturi))
        registry.async_update_entity.assert_called_once_with("button.renamed",new_unique_id="entry_myelectrica_2_trimite_index")
        registry.async_update_entity.reset_mock()
        devices.async_get = lambda _: None
        await ctx["_async_migrare_v3"](None, entry, types.SimpleNamespace(conturi=conturi))
        registry.async_update_entity.assert_not_called()

    async def test_orange_identity_and_masking(self):
        ctx = selected("furnizori/orange.py", {"_id_abonat_orange","_mascheaza_numar_in_text","_mascheaza_msisdn"},
                       {"_text":lambda v:str(v or "").strip(),"re":re})
        raw={"msisdn":"0712345678","subscriberId":"technical-1","profileId":"profile-1"}
        self.assertEqual(ctx["_id_abonat_orange"](raw),"technical-1")
        self.assertEqual(ctx["_id_abonat_orange"]({"msisdn":"0712345678","profileId":"profile-1"}),"profile-1")
        self.assertEqual(ctx["_id_abonat_orange"]({"msisdn":"0712345678","subscriberId":"0712345678"}),"")
        masked=ctx["_mascheaza_numar_in_text"]("Orange 0712345678 / +40 712 345 678",raw["msisdn"])
        self.assertNotIn("0712345678",masked)
        self.assertNotIn("712 345 678",masked)
        self.assertIn("***5678",masked)

    async def test_document_allowlist(self):
        ctx=selected("sensor.py", {"_rezumat_document","_rezumat_documente"}, {})
        doc={"amount":15,"date":"2026-01-01","raw":{"email":"private"},"email":"private","status":{"phone":"private"}}
        self.assertEqual(ctx["_rezumat_document"](doc,{"amount","date","status"}),{"amount":15,"date":"2026-01-01"})

    async def test_deer_expiry_retry_once(self):
        class Connection(Exception): pass
        class Expired(Connection): pass
        ctx={"_SesiuneDeerExpirata":Expired,"EroareConectare":Connection}
        retry=method("furnizori/deer.py","ClientFurnizorDeer","_cu_reautentificare",ctx)
        client=types.SimpleNamespace(_autentificat=True,_asigura_autentificare=AsyncMock())
        op=AsyncMock(side_effect=[Expired(),"ok"])
        self.assertEqual(await retry(client,op),"ok")
        self.assertEqual(op.await_count,2)
        client._asigura_autentificare.reset_mock()
        op=AsyncMock(side_effect=Expired())
        with self.assertRaises(Connection): await retry(client,op)
        self.assertEqual(op.await_count,2)
        client._asigura_autentificare.assert_awaited_once()

    async def test_deo_expiry_retry_once(self):
        class Connection(Exception): pass
        class Expired(Connection): pass
        retry=method("furnizori/deo.py","ClientFurnizorDeo","async_obtine_instantaneu",
                     {"_SesiuneDeoExpirata":Expired,"EroareConectare":Connection})
        client=types.SimpleNamespace(_autentificat=True,_obtine_instantaneu=AsyncMock(side_effect=[Expired(),"ok"]))
        self.assertEqual(await retry(client),"ok")
        self.assertEqual(client._obtine_instantaneu.await_count,2)
        client._obtine_instantaneu=AsyncMock(side_effect=Expired())
        with self.assertRaises(Connection): await retry(client)
        self.assertEqual(client._obtine_instantaneu.await_count,2)

    def test_six_recursion_sites_bounded(self):
        for file,name in [("apa_galati","_pagina_modul"),("polaris","_post_json"),("comprest","_get_json"),
                          ("aquatim","_request"),("rervest","_request"),("retim","_request")]:
            tree=ast.parse((ROOT/"furnizori"/(file+".py")).read_text())
            method_node=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name==name)
            self.assertTrue(any(isinstance(n,ast.Name) and n.id=="retry" for n in ast.walk(method_node)),file)
            calls=[n for n in ast.walk(method_node) if isinstance(n,ast.Call)
                   and isinstance(n.func,ast.Attribute) and n.func.attr==name
                   and isinstance(n.func.value,ast.Name) and n.func.value.id=="self"]
            self.assertTrue(calls,file)
            self.assertTrue(all(any(k.arg=="retry" and isinstance(k.value,ast.Constant) and k.value.value is False for k in c.keywords) for c in calls),file)

    def test_timezone_module_and_versions(self):
        for file in ("yellowgrid_api","premier_energy"):
            tree=ast.parse((ROOT/"furnizori"/(file+".py")).read_text())
            calls=[n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=="ZoneInfo"]
            self.assertEqual(len(calls),1)
            self.assertTrue(any(isinstance(n,ast.Assign) and n.value is calls[0] for n in tree.body))
        version = json.loads((ROOT / "manifest.json").read_text())["version"]
        self.assertRegex(version, r"^\d+\.\d+\.\d+(?:b\d+)?$")
        for file, constant in (
            ("__init__.py", "_FRONTEND_VERSION"),
            ("www/utilitati-romania-panel.js", "UTILITATI_ROMANIA_FRONTEND_VERSION"),
            ("www/utilitati_romania-card.js", "UTILITATI_ROMANIA_FRONTEND_VERSION"),
        ):
            match = re.search(rf'\b{constant}\s*=\s*"([^"]+)"', (ROOT / file).read_text())
            self.assertIsNotNone(match, file)
            self.assertEqual(match.group(1), version, file)

    def test_translation_references_preserve_runtime_romanian(self):
        strings = json.loads((ROOT / "strings.json").read_text())
        romanian = json.loads((ROOT / "translations/ro.json").read_text())
        english = json.loads((ROOT / "translations/en.json").read_text())
        prefix = "[%key:component::utilitati_romania::"

        def resolve(value, visited=()):
            if isinstance(value, dict):
                return {key: resolve(item, visited) for key, item in value.items()}
            if isinstance(value, str) and value.startswith(prefix):
                self.assertTrue(value.endswith("%]"))
                path = tuple(value[len(prefix):-2].split("::"))
                self.assertNotIn(path, visited, "Circular translation reference")
                target = strings
                for key in path:
                    target = target[key]
                return resolve(target, (*visited, path))
            return value

        self.assertEqual(resolve(strings), romanian)
        for runtime in (romanian, english):
            self.assertNotIn("[%key:", json.dumps(runtime, ensure_ascii=False))
