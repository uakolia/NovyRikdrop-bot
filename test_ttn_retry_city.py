import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ttn_retry import RetryError, _resolve_city


def place(name, area, district, ref, label):
    return dict(name=name, area=area, region=district, ref=ref, label=label)


class RetryCityTests(unittest.IsolatedAsyncioTestCase):
    async def test_kyiv_saved_and_legacy_labels(self):
        city = place("Київ", "Київська", "", "kyiv", "місто, Київ, Київська")
        for label in ("м. Київ, Київська обл.", city["label"], "Київ"):
            np = SimpleNamespace(search_city_page=AsyncMock(return_value=dict(cities=[city], has_next=False)))
            self.assertEqual(await _resolve_city(np, label), city)
            np.search_city_page.assert_awaited_once_with("київ", page=1, limit=50)

    async def test_district_and_area_across_pages(self):
        city = place("Зелене", "Київська", "Бучанський", "a", "с. Зелене")
        other = dict(city, region="Броварський", ref="b")
        for label, expected in (("с. Зелене, Бучанський р-н, Київська обл.", city),
                                ("Зелене, Київська обл.", None),
                                ("Зелене, Полтавська обл.", None)):
            np = SimpleNamespace(search_city_page=AsyncMock(side_effect=[
                dict(cities=[other], has_next=True), dict(cities=[city], has_next=False)]))
            if expected:
                self.assertEqual(await _resolve_city(np, label), expected)
            else:
                with self.assertRaises(RetryError):
                    await _resolve_city(np, label)
