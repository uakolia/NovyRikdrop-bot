import unittest
from unittest.mock import patch

import article_key
import catalog
import novaposhta


def tree(art, model, height):
    return {"article": art, "model_ua": model, "height_m": height}


class MultiTTNNamesTests(unittest.TestCase):
    def setUp(self):
        self.a = tree("Cr6G-220", "Грандія", 2.2)
        self.b = tree("Cr3-180", "Українська", 1.8)
        self.names = {
            article_key.canon("Cr6G-220"): "Нью Йорк 2.2 м",
            article_key.canon("Грандія"): "Неправильний пріоритет",
            article_key.canon("Українська"): "Бостон",
        }

    def describe(self, items, names, own=""):
        with patch("aliases.for_user", return_value=names), patch("stock.cached_name", return_value=own):
            return catalog.ttn_description_multi(items, 123)

    def test_article_alias_overrides_model_and_stock(self):
        result = self.describe([(self.a, 1), (self.b, 2)], self.names, own="Грандія")
        self.assertIn("Нью Йорк", result)
        self.assertIn("Бостон", result)
        self.assertNotIn("Грандія", result)
        self.assertNotIn("Неправильний", result)
        self.assertIn("Cr6G-220", result)
        self.assertIn("Cr3-180", result)
        self.assertIn("×2", result)
        self.assertEqual(result.count("2.2 м"), 1)
        self.assertLessEqual(len(novaposhta.safe_description(result)), 100)

    def test_no_aliases_preserves_previous_format(self):
        result = self.describe([(self.a, 1), (self.b, 2)], {}, own="Other")
        self.assertEqual(result, "Штучні ялинки: Cr6G-220 ×1, Cr3-180 ×2")

    def test_missing_alias_uses_sku_not_factory_name(self):
        result = self.describe([(self.a, 1), (self.b, 2)], {article_key.canon(self.a["article"]): "Нью Йорк"})
        self.assertIn("Нью Йорк", result)
        self.assertIn("Cr3-180", result)
        self.assertNotIn("Українська", result)

    def test_single_item_keeps_existing_description(self):
        self.assertEqual(self.describe([(self.a, 1)], self.names), "Штучна ялинка Нью Йорк 2.2 м (Cr6G-220)")

    def test_compacts_without_losing_names_or_quantities(self):
        c = tree("Cr5-240", "Преміум", 2.4)
        names = dict(self.names, **{article_key.canon(c["article"]): "Лос Анджелес"})
        result = self.describe([(self.a, 1), (self.b, 2), (c, 3)], names)
        for name in ("Нью Йорк", "Бостон", "Лос Анджелес"):
            self.assertIn(name, result)
        self.assertIn("×3", result)
        self.assertLessEqual(len(result), 100)
        self.assertNotIn("поз.", result)

    def test_identical_names_and_sizes_never_hide_different_skus(self):
        a = tree("Cr6G-220", "Грандія", 2.2)
        b = tree("Cr7G-220", "Інша", 2.2)
        names = {article_key.canon(it["article"]): "Дуже довга власна назва моделі" for it in (a, b)}
        with self.assertRaisesRegex(ValueError, "100 символів"):
            self.describe([(a, 1), (b, 1)], names)

    def test_unrepresentable_personal_names_fail_instead_of_truncating(self):
        names = {article_key.canon(it["article"]): "Назва " * 12 for it in (self.a, self.b)}
        with self.assertRaisesRegex(ValueError, "100 символів"):
            self.describe([(self.a, 1), (self.b, 1)], names)


if __name__ == "__main__":
    unittest.main()
