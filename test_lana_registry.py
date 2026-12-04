import unittest
from unittest.mock import AsyncMock, patch
import lana_registry as lr

UID = "123"
A = "20400000000001"
B = "20400000000002"
REF = "12345678-1234-1234-1234-123456789012"
SHEET = "22345678-1234-1234-1234-123456789012"
SENDER = {"sender_ref": "sender", "city_ref": "city", "warehouse_ref": "warehouse"}


def row(number=A, owner=UID):
    return {"ttn": number, "dropshipper_id": owner, "order_no": "1",
            "article": "Cr6G-220", "dropshipper": "Lana" if owner == UID else "Other"}


def doc(**kw):
    return dict({"Ref": REF, "ScanSheetNumber": "", "DeletionMark": "0",
                 "Sender": "sender", "CitySender": "city", "SenderAddress": "warehouse",
                 "Description": "Штучна ялинка Нью Йорк 2.2 м",
                 "AdditionalInformation": "Штучна ялинка Нью Йорк 2.2 м"}, **kw)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.item = {"article": "Cr6G-220", "model_ua": "Грандія", "height_m": 2.2}
        self.names = {"CR6G-220": "Нью Йорк 2.2 м"}

    def assess(self, d, code="1", names=None):
        with patch("catalog.by_article", return_value=self.item):
            return lr.assess({A: [row()]}, {A: {"code": code}}, {A: d},
                             self.names if names is None else names, {}, SENDER)

    def test_lana_owner_and_dedupe(self):
        groups, skipped = lr.group_orders([row(), row(), row(B, "999")], UID)
        self.assertEqual(set(groups), {A})
        self.assertEqual(len(groups[A]), 2)
        self.assertFalse(skipped)

    def test_mixed_owner_rejected(self):
        groups, skipped = lr.group_orders([row(), row(A, "999")], UID)
        self.assertFalse(groups)
        self.assertIn(A, skipped)

    def test_ambiguous_lana_rejected(self):
        with self.assertRaises(lr.RegistryError):
            lr.find_lana([{"tg_id": "123", "name": "Lana"}, {"tg_id": "456", "name": "Лана"}], [])

    def test_correct_alias_ready(self):
        self.assertEqual(set(self.assess(doc())[0]), {A})

    def test_wrong_alias_excluded(self):
        self.assertIn(A, self.assess(doc(Description="Грандія"))[1])
        self.assertIn(A, self.assess(doc(AdditionalInformation="Грандія"))[1])

    def test_no_personal_name_excluded(self):
        self.assertIn(A, self.assess(doc(), names={})[1])

    def test_already_registered(self):
        ready, skipped, already = self.assess(doc(ScanSheetNumber="105-1234"))
        self.assertFalse(ready)
        self.assertEqual(already, 1)

    def test_missing_membership_field(self):
        d = doc()
        del d["ScanSheetNumber"]
        self.assertIn(A, self.assess(d)[1])

    def test_only_unshipped(self):
        for code in ("", "2", "3", "4", "9", "10", "11"):
            self.assertFalse(self.assess(doc(), code)[0])

    def test_wrong_sender(self):
        self.assertFalse(self.assess(doc(Sender="other"))[0])

    def test_deleted(self):
        self.assertFalse(self.assess(doc(DeletionMark="1"))[0])


class WriteTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_rename_and_verify(self):
        title = "Реєстр Лана Гордійчук М.С. №105-1234 від 04.12.2026"
        with patch("novaposhta._call", new_callable=AsyncMock) as call:
            call.side_effect = [
                [{"Ref": SHEET, "Number": "105-1234", "Date": "2026-12-04 09:00:00",
                  "Success": [{"Ref": REF, "Number": A}]}],
                [],
                [{"Ref": SHEET, "Number": "105-1234", "Description": title}],
            ]
            out = await lr.create_registry({A: doc()})
            self.assertEqual(out["confirmed"], {A})
            self.assertTrue(out["rename_ok"])
            self.assertEqual(out["name"], title)
            self.assertEqual(call.await_args_list[0].args, ("ScanSheet", "insertDocuments", {"DocumentRefs": [REF]}))

    async def test_no_retry_on_uncertain_insert(self):
        with patch("novaposhta._call", new_callable=AsyncMock, side_effect=TimeoutError) as call:
            with self.assertRaises(lr.RegistryError):
                await lr.create_registry({A: doc()})
            self.assertEqual(call.await_count, 1)

    async def test_partial_acceptance_reported(self):
        with patch("novaposhta._call", new_callable=AsyncMock) as call:
            call.side_effect = [
                [{"Ref": SHEET, "Number": "105-1234", "Date": "2026-12-04", "Success": [{"Number": A}]}],
                [], [],
            ]
            out = await lr.create_registry({A: doc(), B: doc()})
            self.assertEqual(out["confirmed"], {A})
            self.assertEqual(out["missing"], {B})
            self.assertFalse(out["rename_ok"])

    async def test_empty_never_writes(self):
        with patch("novaposhta._call", new_callable=AsyncMock) as call:
            with self.assertRaises(lr.RegistryError):
                await lr.create_registry({})
            call.assert_not_awaited()



class LiveReadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(setattr, lr, '_next_read_at', 0.0)
        self.addCleanup(setattr, lr, '_cooldown_until', 0.0)
        lr._next_read_at = 0.0
        lr._cooldown_until = 0.0

    async def test_tracking_without_customer_phones(self):
        with patch("novaposhta._call", new_callable=AsyncMock, return_value=[
                {"Number": A, "StatusCode": 1}]) as call:
            out = await lr.tracking_statuses({A: [{"recipient_phone": "bad"}]})
            self.assertEqual(out[A]["code"], "1")
            call.assert_awaited_once_with("TrackingDocument", "getStatusDocuments",
                                          {"Documents": [{"DocumentNumber": A}]})

    async def test_bulk_lookup_filters_unrelated_documents(self):
        C = "20400000000003"
        rows = {A: [dict(row(), created_at=lr.config.now().date().isoformat())],
                B: [dict(row(B), created_at=lr.config.now().date().isoformat())]}
        with patch("novaposhta._call", new_callable=AsyncMock, return_value=[
                doc(IntDocNumber=A), doc(IntDocNumber=B), doc(IntDocNumber=C)]) as call:
            out = await lr.documents_for(rows)
            self.assertEqual(set(out), {A, B})
            self.assertEqual(call.await_count, 1)
            props = call.await_args.args[2]
            self.assertNotIn("IntDocNumber", props)
            self.assertEqual(props["GetFullList"], "1")

    async def test_misspelled_rate_limit_retries_once(self):
        with patch("novaposhta._call", new_callable=AsyncMock,
                   side_effect=[lr.np.NPError("To many requests"), []]) as call, \
             patch("lana_registry.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertEqual(await lr.np_read("InternetDocument", "getDocumentList", {}), [])
            self.assertEqual(call.await_count, 2)
            sleep.assert_any_await(lr.RATE_RETRY_DELAY)

    async def test_repeated_rate_limit_stops_bulk_scan_and_blocks_next_run(self):
        with patch("novaposhta._call", new_callable=AsyncMock,
                   side_effect=lr.np.NPError("To many requests")) as call, \
             patch("lana_registry.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(lr.RegistryError, "120 с"):
                await lr.documents_for({A: [row()], B: [row(B)]})
            self.assertEqual(call.await_count, 2)
            with self.assertRaisesRegex(lr.RegistryError, "обмежила запити"):
                await lr.run(preview=True)
            self.assertEqual(call.await_count, 2)

    async def test_transient_read_retries(self):
        with patch("novaposhta._call", new_callable=AsyncMock,
                   side_effect=[lr.np.NPError("Too many requests"), []]) as call, \
             patch("lana_registry.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await lr.np_read("InternetDocument", "getDocumentList", {}), [])
            self.assertEqual(call.await_count, 2)

    async def test_provider_error_has_method_and_no_key(self):
        with patch("np_store.get", return_value="secret-key-test"), \
             patch("novaposhta._call", new_callable=AsyncMock,
                   side_effect=lr.np.NPError("DateTimeFrom is not valid secret-key-test")) as call:
            with self.assertRaisesRegex(lr.RegistryError, "getDocumentList: DateTimeFrom is not valid") as cm:
                await lr.np_read("InternetDocument", "getDocumentList", {})
            self.assertNotIn("secret-key-test", str(cm.exception))
            self.assertEqual(call.await_count, 1)

    async def test_preview_failure_does_not_write(self):
        with patch("lana_registry.collect", new_callable=AsyncMock, side_effect=TypeError("private")), \
             patch("lana_registry.create_registry", new_callable=AsyncMock) as write:
            with self.assertRaisesRegex(lr.RegistryError, "TypeError"):
                await lr.run(preview=True)
            write.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
