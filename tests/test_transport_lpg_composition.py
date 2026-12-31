from services.transport_lpg_composition import KEY, save_composition, composition_for_month
import unittest

class CompositionTest(unittest.TestCase):
    def record(self, **overrides):
        return dict({"desde":"2026-11", "hasta":"2027-01", "propano":"73.7", "butano":"26.3",
                     "dictamen":"TEST-001", "rfc_dictamen":"AAA010101AAA",
                     "fecha_emision":"2026-10-31", "confirmado":True}, **overrides)

    def test_ranges_and_preserve(self):
        meta = save_composition({"otro":"valor"}, self.record())
        self.assertEqual(meta["otro"], "valor")
        self.assertEqual(set(meta[KEY]), {"2026-11","2026-12","2027-01"})
        self.assertEqual(composition_for_month(meta, "2026-12")["propano"], "73.7")
        with self.assertRaises(ValueError):
            composition_for_month(meta, "2027-02")
        changed = save_composition(meta, self.record(desde="2026-12", hasta="2026-12", propano="75.6", butano="24.4"))
        self.assertEqual(composition_for_month(changed,"2026-11")["propano"],"73.7")
        self.assertEqual(composition_for_month(changed,"2026-12")["propano"],"75.6")

    def test_invalid(self):
        for overrides in ({"propano":"NaN"},{"propano":"73.71"},{"dictamen":""},
                          {"rfc_dictamen":"ABC"},{"hasta":"2026-10"},{"fecha_emision":"invalid"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                save_composition({},self.record(**overrides))

    def test_pending_composition_is_saved_but_not_exported(self):
        meta = save_composition({}, self.record(confirmado=False, dictamen="", rfc_dictamen="", fecha_emision=""))
        self.assertEqual(meta[KEY]["2026-12"]["propano"], "73.7")
        self.assertFalse(meta[KEY]["2026-12"]["confirmado"])
        with self.assertRaisesRegex(ValueError, "pendiente de respaldo"):
            composition_for_month(meta, "2026-12")
        completed = save_composition(meta, self.record())
        self.assertTrue(composition_for_month(completed, "2026-12")["confirmado"])

    def test_partial_evidence_and_verified_protection(self):
        pending = save_composition({}, self.record(confirmado=False, dictamen="", fecha_emision=""))
        self.assertEqual(pending[KEY]["2026-12"]["rfc_dictamen"], "AAA010101AAA")
        with self.assertRaises(ValueError):
            save_composition({}, self.record(confirmado=False, rfc_dictamen="invalid"))
        with self.assertRaises(ValueError):
            save_composition({}, self.record(confirmado=False, fecha_emision="invalid"))
        with self.assertRaises(ValueError):
            save_composition(save_composition({}, self.record()), self.record(confirmado=False))
