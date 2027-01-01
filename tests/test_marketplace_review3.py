"""Offline checks for the final Marketplace review; no provider requests."""
import ast
import copy
from datetime import date, datetime
import types
import unittest

import yaml

from test_marketplace_regressions import ROOT, selected
from test_marketplace_review2 import method


class Review3(unittest.TestCase):
    def setUp(self):
        tree = ast.parse((ROOT / "sensor.py").read_text())
        allowlist = next(
            node for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "_CAMPURI_FACTURA_ENGIE"
                    for target in node.targets)
        )
        self.ctx = selected("sensor.py", {"_rezumat_document", "_rezumat_documente"}, {
            "_engie_date_tehnice_sensor": lambda cont: ("poc", "gaz", "installation"),
        })
        exec(compile(ast.Module(body=[allowlist], type_ignores=[]), "sensor.py", "exec"), self.ctx)
        self.attributes = method("sensor.py", "SenzorContEngie", "extra_state_attributes", self.ctx).fget

    def sensor(self, key, invoices):
        cont = types.SimpleNamespace(
            date_brute={"facturi": invoices}, id_cont="test-gaz",
            id_contract="contract", adresa="test", tip_serviciu="gaz",
        )
        return types.SimpleNamespace(
            _cont_actual=cont,
            coordinator=types.SimpleNamespace(intrare=types.SimpleNamespace(entry_id="entry")),
            entity_description=types.SimpleNamespace(key=key),
        )

    def test_engie_invoice_attributes_all_five_sensors(self):
        safe = {
            "invoiceNumber": "F-001", "issue_date": "2026-12-01",
            "dueDate": "2026-12-15", "invoiceAmount": 120.5, "restDePlata": 0.0,
            "currency": "RON", "paymentStatus": "paid",
        }
        raw = dict(safe, email="private@example.invalid", phone="private-phone",
                   customerId="private-customer", contractAccount="private-contract",
                   pdfToken="private-token", raw={"address": "private-address"},
                   invoice_id={"nested": "private"}, amount=["private"])
        invoices = [raw] + [dict(raw, invoiceNumber=f"F-{index:03d}") for index in range(2, 14)]
        before = copy.deepcopy(invoices)
        for key in ("numar_facturi", "arhiva_facturi", "factura_restanta",
                    "valoare_ultima_factura", "urmatoarea_scadenta"):
            with self.subTest(key=key):
                attrs = self.attributes(self.sensor(key, invoices))
                self.assertEqual(attrs["numar_facturi"], 13)
                self.assertEqual(attrs["ultima_factura"], safe)
                if key == "arhiva_facturi":
                    self.assertEqual(len(attrs["ultimele_10_facturi"]), 10)
                    self.assertEqual(attrs["ultimele_10_facturi"],
                                     [dict(safe, invoiceNumber=item["invoiceNumber"]) for item in invoices[:10]])
                else:
                    self.assertNotIn("ultimele_10_facturi", attrs)
        self.assertEqual(invoices, before, "Source records must not be modified")

    def test_engie_empty_invoice_history(self):
        attrs = self.attributes(self.sensor("arhiva_facturi", []))
        self.assertEqual(attrs["numar_facturi"], 0)
        self.assertIsNone(attrs["ultima_factura"])
        self.assertEqual(attrs["ultimele_10_facturi"], [])

    def test_engie_dashboard_uses_mapped_invoices_not_raw_sensor_attributes(self):
        ctx = selected("facturi_agregate.py", {
            "_sort_key_for_date", "_factura_latest_key", "_latest_invoice_ids_by_group",
        }, {"date": date, "datetime": datetime})
        first = types.SimpleNamespace(id_cont="gaz", id_factura="F-001", data_emitere=date(2026, 11, 1),
                                     data_scadenta=date(2026, 11, 15))
        latest = types.SimpleNamespace(id_cont="gaz", id_factura="F-002", data_emitere=date(2026, 12, 1),
                                      data_scadenta=date(2026, 12, 15))
        other = types.SimpleNamespace(id_cont="curent", id_factura="F-003", data_emitere=date(2026, 12, 1),
                                     data_scadenta=date(2026, 12, 15))
        self.assertEqual(ctx["_latest_invoice_ids_by_group"]([first, latest, other]), {"F-002", "F-003"})
        aggregation = (ROOT / "facturi_agregate.py").read_text()
        self.assertIn("facturi_de_afisat = list(instantaneu.facturi or [])", aggregation)
        for file in ("www/utilitati_romania-card.js", "www/utilitati-romania-panel.js"):
            frontend = (ROOT / file).read_text()
            self.assertIn("utilitati_romania/dashboard_payload", frontend)
            self.assertNotIn("ultimele_10_facturi", frontend)

    def test_submit_reading_requires_config_entry(self):
        services = yaml.safe_load((ROOT / "services.yaml").read_text())
        fields = services["submit_reading"]["fields"]
        self.assertIs(fields["entry_id"]["required"], True)
        self.assertIs(fields["provider"]["required"], True)
        self.assertIs(fields["value"]["required"], True)
        self.assertIs(fields["id_cont"]["required"], False)
        self.assertIs(fields["id_contract"]["required"], False)
        source = (ROOT / "__init__.py").read_text()
        self.assertIn("if (not entry_id or not isinstance(coordonator, CoordonatorUtilitatiRomania)", source)


if __name__ == "__main__":
    unittest.main()
