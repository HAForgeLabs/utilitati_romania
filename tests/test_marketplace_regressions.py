"""Offline regression tests for Marketplace review; no real credentials or HTTP.

Method bodies are loaded with AST to keep these checks runnable outside HA.
Full config-entry lifecycle still needs Home Assistant runtime testing.
"""
import ast
import asyncio
import copy
import importlib.util
import sys
import types
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "utilitati_romania"


def selected(path, names, context):
    tree = ast.parse((ROOT / path).read_text())
    tree.body = [
        ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
        *[node for node in tree.body if getattr(node, "name", None) in names],
    ]
    exec(compile(ast.fix_missing_locations(tree), path, "exec"), context)
    return context


class MarketplaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Minimal HA storage and HTTP doubles. The real license module is executed.
        self.storage = {}
        self.posts = []
        self.remote = {"valid": True, "status": "active", "plan": "lifetime", "expires_at": None}
        self.hass = types.SimpleNamespace(data={}, config=types.SimpleNamespace(location_name="private",
            config_dir="/config", internal_url="https://private.local", external_url=""))
        self.saved_modules = {}

        def module(name, **fields):
            self.saved_modules[name] = sys.modules.get(name)
            item = types.ModuleType(name)
            item.__dict__.update(fields)
            sys.modules[name] = item
            return item

        class Store:
            def __class_getitem__(cls, _): return cls
            def __init__(_, hass, version, name): _.name = name
            async def async_load(_): return copy.deepcopy(self.storage.get(_.name))
            async def async_save(_, value): self.storage[_.name] = copy.deepcopy(value)

        class Response:
            status = 200
            async def __aenter__(inner): return inner
            async def __aexit__(inner, *_): pass
            async def json(inner, **_): return copy.deepcopy(self.remote)

        def post(url, **kwargs):
            self.posts.append((url, kwargs["json"]))
            return Response()

        async def instance_id(_):
            return "8bf3c5aebcfe484d96ebd4c751947857"

        module("homeassistant")
        module("homeassistant.const", Platform=types.SimpleNamespace(**{key:key.lower() for key in ("SENSOR","BUTTON","BINARY_SENSOR","NUMBER","TEXT","SELECT")}))
        module("homeassistant.config_entries", ConfigEntry=object)
        module("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
        module("homeassistant.helpers")
        module("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda _: types.SimpleNamespace(post=post))
        module("homeassistant.helpers.storage", Store=Store)
        module("homeassistant.helpers.instance_id", async_get=instance_id)
        module("homeassistant.helpers.event", async_call_later=lambda *_: None)
        pkg = module("ur_test"); pkg.__path__ = [str(ROOT)]
        for name in ("const", "exceptions", "licentiere"):
            spec = importlib.util.spec_from_file_location(f"ur_test.{name}", ROOT / f"{name}.py")
            obj = importlib.util.module_from_spec(spec)
            self.saved_modules[spec.name] = sys.modules.get(spec.name)
            sys.modules[spec.name] = obj
            spec.loader.exec_module(obj)
        self.lic = sys.modules["ur_test.licentiere"]

    async def asyncTearDown(self):
        for name, old in self.saved_modules.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    async def test_daily_license_shared_across_accounts_and_restart(self):
        l = self.lic
        result = await asyncio.gather(*[l.async_valideaza_licenta(self.hass,"DEMO-KEY", user)
                                           for user in ("a@example.invalid","b@example.invalid")])
        self.assertTrue(all(x.valida for x in result))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(set(self.posts[0][1]), {"license_key", "fingerprint", "legacy_fingerprint", "fingerprint_version", "product"})
        self.hass.data = {}
        self.assertTrue((await l.async_valideaza_licenta(self.hass,"DEMO-KEY","third")).valida)
        self.assertEqual(len(self.posts), 1)
        self.assertTrue((await l.async_valideaza_licenta(self.hass,"OTHER-KEY","third")).valida)
        self.assertEqual(len(self.posts), 2)

    async def test_trial_expiry_is_not_extended(self):
        l = self.lic
        old_exp = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        old_check = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        await l.async_salveaza_licenta_globala(self.hass, "TRIAL", "old-user",
            l.RezultatLicenta(False,"expired",plan="trial_90d",expira_la=old_exp,verificata_la=old_check))
        self.remote = {"valid": True, "status":"trial", "plan":"trial_90d",
                       "expires_at": (datetime.now(UTC)+timedelta(days=90)).isoformat()}
        result = await l.async_valideaza_licenta(self.hass,"TRIAL","old-user")
        self.assertFalse(result.valida)
        self.assertEqual(result.expira_la,old_exp)

    async def test_typed_key_is_one_shot(self):
        l = self.lic
        l.async_seteaza_cod_licenta_temporar(self.hass, "admin", "DEMO-KEY")
        self.assertEqual(l.async_consuma_cod_licenta_temporar(self.hass, "other"), "")
        self.assertEqual(l.async_consuma_cod_licenta_temporar(self.hass, "admin"), "DEMO-KEY")
        self.assertEqual(l.async_consuma_cod_licenta_temporar(self.hass, "admin"), "")
        l.async_seteaza_cod_licenta_temporar(self.hass, "admin", "DEMO-KEY")
        self.hass.data = {}
        self.assertEqual(l.async_consuma_cod_licenta_temporar(self.hass, "admin"), "")

    async def test_migration_preserves_effective_credentials_and_runs_once(self):
        entry = types.SimpleNamespace(version=1, minor_version=1, entry_id="test",
            data={"utilizator":"old", "parola":"old", "furnizor":"eon","cookie":"keep"},
            options={"utilizator":"new","parola":"new-password","interval":4})
        def update(item, **kw): item.__dict__.update(kw)
        self.hass.config_entries = types.SimpleNamespace(async_update_entry=update)
        migration = AsyncMock()
        context = selected("__init__.py", {"async_migrate_entry"}, {"DOMENIU":"ur","CONF_FURNIZOR":"furnizor",
            "_async_load_startup_snapshot":AsyncMock(return_value=object()),"_migrare_unique_ids":migration})
        self.assertTrue(await context["async_migrate_entry"](self.hass,entry))
        self.assertEqual(entry.data["parola"],"new-password")
        self.assertEqual(entry.data["cookie"],"keep")
        self.assertEqual(entry.options,{"interval":4})
        entry.data["parola"] = "reauth-password"
        self.assertTrue(await context["async_migrate_entry"](self.hass,entry))
        self.assertEqual(entry.data["parola"],"reauth-password")
        self.assertEqual(migration.await_count,1)

    async def test_old_unique_only_no_entity_rename(self):
        current = types.SimpleNamespace(platform="ur", unique_id="current", domain="sensor",entity_id="sensor.user_renamed")
        legacy = types.SimpleNamespace(platform="ur", unique_id="legacy",domain="sensor",entity_id="sensor.keep_history")
        reg = types.SimpleNamespace(async_get_entity_id=Mock(return_value=None),async_update_entity=Mock())
        er = types.SimpleNamespace(async_get=lambda _:reg,async_entries_for_config_entry=lambda *_:[current,legacy])
        context = selected("__init__.py",{"_migrare_unique_ids"},{"DOMENIU":"ur","er":er,
            "_migrare_senzori_eon":lambda *_:{"legacy":("new","ignored"),"current":("current","ignored")},
            "_LOGGER":Mock()})
        await context["_migrare_unique_ids"](self.hass,types.SimpleNamespace(entry_id="entry",data={"furnizor":"eon"}),object())
        reg.async_update_entity.assert_called_once_with("sensor.keep_history",new_unique_id="new")

    async def test_cookie_isolation_config_flow(self):
        import aiohttp
        from yarl import URL
        connector = aiohttp.TCPConnector()
        def create(_, **kwargs):
            kwargs.pop("auto_cleanup",None)
            return aiohttp.ClientSession(connector=connector,connector_owner=False,**kwargs)
        ctx = selected("config_flow.py",{"_creeaza_sesiune_dedicata","_elibereaza_sesiune_dedicata"},
            {"aiohttp":aiohttp,"async_create_clientsession":create})
        a,b = [ctx["_creeaza_sesiune_dedicata"](self.hass) for _ in range(2)]
        try:
            url=URL("https://portal.example.invalid/")
            a.cookie_jar.update_cookies({"session":"account-a"},url)
            b.cookie_jar.update_cookies({"session":"account-b"},url)
            self.assertEqual(a.cookie_jar.filter_cookies(url)["session"].value,"account-a")
            self.assertEqual(b.cookie_jar.filter_cookies(url)["session"].value,"account-b")
            ctx["_elibereaza_sesiune_dedicata"](a)
            self.assertFalse(connector.closed)
            self.assertEqual(b.cookie_jar.filter_cookies(url)["session"].value,"account-b")
        finally:
            ctx["_elibereaza_sesiune_dedicata"](a)
            ctx["_elibereaza_sesiune_dedicata"](b)
            await connector.close()

    async def test_diagnostics_do_not_export_raw_portal_data(self):
        def redact(value, keys):
            if isinstance(value, dict):
                return {k:"**REDACTED**" if k in keys else redact(v,keys) for k,v in value.items()}
            if isinstance(value, list):
                return [redact(v,keys) for v in value]
            return value
        entry = types.SimpleNamespace(entry_id="private-id",title="private name",version=1,minor_version=2,
            data={"furnizor":"eon","utilizator":"private-login","parola":"private-password","opaque":"private-token"},
            options={"email":"private-email","telefon":"private-phone"})
        instant = types.SimpleNamespace(furnizor="eon",conturi=[types.SimpleNamespace(id_cont="private-account",
            nume="private-name",adresa="private-address",id_contract="private-contract")],facturi=[],consumuri=[],
            extra={"random":"private-secret"})
        self.hass.data={"ur":{entry.entry_id:types.SimpleNamespace(data=instant)}}
        fields={"utilizator","parola","cheie_licenta","titlu","nume","adresa","id_cont","id_contract","id_factura","entry_id"}
        ctx=selected("diagnostics.py",{"_rezuma_instantaneu","_coordonator","_rezuma_intrare","async_get_config_entry_diagnostics"},
            {"DOMENIU":"ur","CONF_FURNIZOR":"furnizor","FURNIZOR_ADMIN_GLOBAL":"admin","_CAMPURI_REDACTATE":fields,"async_redact_data":redact})
        result=await ctx["async_get_config_entry_diagnostics"](self.hass,entry)
        self.assertNotIn("private",repr(result))
        self.assertEqual(result["instantaneu"]["conturi"],1)

    async def test_tls_context_uses_verified_intermediate(self):
        import ssl, certifi, hashlib
        from functools import lru_cache
        ctx=selected("furnizori/apa_galati.py",{"_context_ssl_apa_galati"},
            {"ssl":ssl,"certifi":certifi,"Path":Path,"lru_cache":lru_cache,"__file__":str(ROOT/"furnizori/apa_galati.py")})
        sslctx=await asyncio.to_thread(ctx["_context_ssl_apa_galati"])
        self.assertTrue(sslctx.check_hostname)
        self.assertEqual(sslctx.verify_mode,ssl.CERT_REQUIRED)
        self.assertFalse(sslctx.verify_flags & getattr(ssl,"VERIFY_X509_PARTIAL_CHAIN",0))
        pem=(ROOT/"furnizori/certificates/sectigo_ov_r36.pem").read_text()
        self.assertEqual(hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest(),
            "6542d176bed50f193c0ce297ae44ecd8a0a86bec2ede682769344059b4e78530")

    async def test_server_failure_throttled_and_no_trial_reset(self):
        l=self.lic
        calls=0
        async def offline(*_):
            nonlocal calls
            calls+=1
            return l.RezultatLicenta(False,"unknown",eroare_conectare=True,verificata_la=l._acum_utc_iso())
        l._async_valideaza_licenta_remote=offline
        self.assertTrue((await l.async_valideaza_licenta(self.hass,"TRIAL","a")).eroare_conectare)
        self.hass.data={}
        self.assertTrue((await l.async_valideaza_licenta(self.hass,"TRIAL_90D","b")).eroare_conectare)
        self.assertEqual(calls,1)

    async def test_review_static_checks(self):
        s=(ROOT/"sensor.py").read_text()
        for field in ("'Email'","'PhoneNumber'","'MobilePhoneNumber'","'TaxNumber'"):
            self.assertNotIn(field,s)
        self.assertNotIn("self.hass.components.persistent_notification.create", (ROOT/"button.py").read_text())
        self.assertIn("await asyncio.to_thread(",(ROOT/"furnizori/nova.py").read_text())
        for name in ("hidroelectrica_api","apa_galati","apa_canal"):
            src=(ROOT/"furnizori"/f"{name}.py").read_text()
            for bad in ("CERT_NONE","verify=False","ssl=False","check_hostname = False"):
                self.assertNotIn(bad,src)


if __name__ == "__main__":
    unittest.main()
