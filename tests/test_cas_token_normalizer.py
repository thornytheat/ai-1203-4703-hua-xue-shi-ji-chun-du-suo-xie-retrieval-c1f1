"""Unit tests for M1 cas_token_normalizer (TRAP-45, TRAP-08)."""

from __future__ import annotations

import unittest

from lab_reagent_synonym.cas_token_normalizer import (
    CasTokenNormalizerService,
    QueryNormalizationResult,
)
from lab_reagent_synonym.cas_token_normalizer.service import (
    canonicalize_cas_string,
    verify_cas_checksum,
)


class TestCasTokenNormalizer(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CasTokenNormalizerService()

    def test_trap45_mixed_cjk_emoji_fullwidth_subscript_offsets(self) -> None:
        """TRAP-45: Normalized tokens slice back to exact original characters with emoji and subscripts."""
        raw = "🧪 Ｈ₂ＳＯ₄（优级纯） CAS：07664－93－9 货号000304"
        result = self.svc.normalize_query(raw)
        self.assertIsInstance(result, QueryNormalizationResult)
        self.assertGreaterEqual(len(result.tokens), 4)
        for tok in result.tokens:
            self.assertEqual(raw[tok.start_offset:tok.end_offset], tok.raw_slice)
        norm_terms = [tok.normalized for tok in result.tokens]
        self.assertIn("H2SO4", norm_terms)
        self.assertIn("优级纯", norm_terms)
        self.assertIn("07664-93-9", norm_terms)
        self.assertIn("000304", norm_terms)

    def test_trap45_combining_marks_and_nfkc_offset_alignment(self) -> None:
        """TRAP-45: Combining accents and fullwidth punctuation keep exact original char boundaries."""
        raw = "Ethano\u0301l（ＡＲ）　ＣＡＳ:00064-17-5"
        result = self.svc.normalize_query(raw)
        for tok in result.tokens:
            self.assertEqual(raw[tok.start_offset:tok.end_offset], tok.raw_slice)
        cas_tok = next(t for t in result.tokens if t.token_kind == "CAS")
        self.assertEqual(cas_tok.normalized, "00064-17-5")
        self.assertEqual(raw[cas_tok.start_offset:cas_tok.end_offset], "00064-17-5")

    def test_trap08_cas_and_sku_leading_zeros_preserved(self) -> None:
        """TRAP-08: Leading zeros in CAS numbers and 6-digit inventory SKUs are never integer-stripped."""
        raw = "申领 00064-17-5 货号:000108 及 00075-05-8"
        result = self.svc.normalize_query(raw)
        cas_vals = [m.cas_string for m in result.cas_matches]
        self.assertEqual(cas_vals, ["00064-17-5", "00075-05-8"])
        self.assertTrue(all(m.checksum_valid for m in result.cas_matches))
        sku_vals = [m.sku_code for m in result.sku_matches]
        self.assertEqual(sku_vals, ["000108"])
        self.assertEqual(canonicalize_cas_string("０００６４－１７－５"), "00064-17-5")

    def test_cas_checksum_validation_detects_corrupted_digit(self) -> None:
        """Corrupted CAS check digit sets checksum_valid=False and emits diagnostic code."""
        self.assertTrue(verify_cas_checksum("00064-17-5"))
        self.assertFalse(verify_cas_checksum("00064-17-9"))
        res = self.svc.normalize_query("乙醇 00064-17-9")
        self.assertEqual(len(res.cas_matches), 1)
        self.assertFalse(res.cas_matches[0].checksum_valid)
        self.assertIn("CAS_CHECKSUM_MISMATCH:00064-17-9", res.diagnostics)

    def test_purity_grade_and_volume_extraction(self) -> None:
        """Extracts Chinese/English purity grades and normalizes liter/milliliter volumes."""
        res_ml = self.svc.normalize_query("色谱纯 乙腈 2500mL")
        self.assertEqual(res_ml.detected_grades, ("HPLC",))
        self.assertEqual(res_ml.detected_volume_ml, 2500)

        res_l = self.svc.normalize_query("质谱纯 MeOH 2.5L")
        self.assertEqual(res_l.detected_grades, ("LC-MS",))
        self.assertEqual(res_l.detected_volume_ml, 2500)

    def test_empty_and_punctuation_only_query_diagnostics(self) -> None:
        """Empty or whitespace-only queries produce EMPTY_QUERY diagnostic without crashing."""
        res = self.svc.normalize_query("   \t\n  ")
        self.assertEqual(res.tokens, ())
        self.assertIn("EMPTY_QUERY", res.diagnostics)
        with self.assertRaises(TypeError):
            self.svc.normalize_query(12345)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
