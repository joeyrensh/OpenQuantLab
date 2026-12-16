from hashlib import sha256
import json
import ssl
from unittest.mock import patch
import unittest
from urllib.request import Request

from finance.utility import industry_directory as directory


CATALOG = """
<table>
<tr><th>行业代码</th><th>指数代码</th><th>一级行业</th><th>二级行业</th><th>三级行业</th><th>指数类别</th></tr>
<tr><td>750000</td><td>801960</td><td>石油石化</td><td></td><td></td><td>一级行业</td></tr>
<tr><td>750300</td><td>801963</td><td>石油石化</td><td>炼化及贸易</td><td></td><td>二级行业</td></tr>
<tr><td>750301</td><td>859631</td><td>石油石化</td><td>炼化及贸易</td><td>炼油化工</td><td>三级行业</td></tr>
</table>
"""
COMPONENT_PAGE = """
<link rel="canonical" href="https://www.legulegu.com/stockdata/index-composition?industryCode=859631.SI">
<span id="filter-result-count">共 <strong>2</strong> 只成分股</span>
<input type="date" id="datePicker" value="2026-12-15">
<table>
<tr class="index-basic-composition-item"><td>1</td><td>600028.SH</td><td>中国石化</td></tr>
<tr class="index-basic-composition-item"><td>2</td><td>002493.SZ</td><td>荣盛石化</td></tr>
</table>
"""


class IndustryDirectoryTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(directory._online_catalog.cache_clear)

    def test_online_catalog_and_page_keep_exact_membership_metadata(self):
        with patch.object(directory, "_download", side_effect=[
            CATALOG, directory.IndustrySourceError("Official source unavailable"), COMPONENT_PAGE,
        ]):
            catalog = directory.industry_catalog("cn", "online")
            result = directory.industry_constituents("cn", "online", "859631", limit=1)
        self.assertEqual(catalog["classification"], "申万2021")
        self.assertEqual(result["industry"], {
            "code": "859631", "name": "炼油化工", "parent": "炼化及贸易", "level": 3,
        })
        self.assertIsNone(result["as_of"])
        self.assertEqual(result["rows"], [{"SYMBOL": "SH600028", "NAME": "中国石化"}])
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["next_offset"], 1)
        self.assertTrue(result["complete"])

    def test_inconsistent_or_repeated_members_are_not_confirmable(self):
        partial_page = COMPONENT_PAGE.replace("002493.SZ", "600028.SH")
        with patch.object(directory, "_download", side_effect=[
            CATALOG, directory.IndustrySourceError("Official source unavailable"), partial_page,
        ]):
            result = directory.industry_constituents("cn", "online", "859631")
        self.assertFalse(result["complete"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["rows"]), 1)
        self.assertIsNone(result["next_offset"])

    def test_official_source_is_preferred_without_claiming_admission_date_as_snapshot(self):
        official = json.dumps({"code": "200", "data": {
            "count": 1, "next": None, "results": [{
                "stockcode": "600028", "stockname": "中国石化", "beginningdate": "2021-12-13",
            }],
        }})
        with (
            patch.object(directory, "_download", side_effect=[CATALOG, official]) as download,
            patch.object(directory.FileInfo, "latest_instruments", return_value=({"SH600028": "中国石化"}, None)),
        ):
            result = directory.industry_constituents("cn", "online", "859631")
        self.assertTrue(result["complete"])
        self.assertIsNone(result["as_of"])
        self.assertEqual(result["rows"], [{"SYMBOL": "SH600028", "NAME": "中国石化"}])
        self.assertIn("swsresearch.com", result["source_url"])
        self.assertEqual(download.call_count, 2)

    def test_official_tls_completes_the_chain_without_loosening_verification(self):
        context = directory._sw_tls_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertFalse(context.verify_flags & getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0))
        fingerprints = {sha256(cert).hexdigest() for cert in context.get_ca_certs(binary_form=True)}
        self.assertIn("05dc9edc0fddfa975a1432ef806ec780078b5362ad45af76db15c907630db25d", fingerprints)

    def test_official_tls_request_does_not_redirect_with_that_context_to_another_host(self):
        with self.assertRaisesRegex(directory.IndustrySourceError, "different host"):
            directory._SourceRedirect().redirect_request(
                Request(directory._SW_COMPONENT_URL), None, 302, "Found", {}, directory._COMPONENT_PAGE_URL,
            )

    def test_invalid_code_is_rejected_without_constituent_request(self):
        with patch.object(directory, "_download", return_value=CATALOG) as download:
            with self.assertRaisesRegex(ValueError, "Unknown SW index code"):
                directory.industry_constituents("cn", "online", "801999")
        download.assert_called_once_with(directory._SW_CATALOG_URL)

    def test_unsupported_online_market_does_not_fall_back_to_local(self):
        with patch.object(directory, "_download") as download:
            with self.assertRaisesRegex(ValueError, "A-shares only"):
                directory.industry_catalog("us", "online")
        download.assert_not_called()
