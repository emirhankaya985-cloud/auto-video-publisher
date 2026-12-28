import unittest

from ntfy_phone_report import PHONE_BODY_LIMIT, compact_phone_report


ACCOUNTS = [
    "🌱 Tarladaki Fasulye",
    "🐧 Beyinsiz Penguen",
    "❤️ Gönle Düşen",
    "😂 Daily Laugh Lab",
    "🎬 Film Mağarası",
    "📺 ToonZone",
]


class PhoneReportTests(unittest.TestCase):
    def make_long_report(self):
        lines = ["🌙 GÜNLÜK SOSYAL MEDYA RAPORU — 20.10.2026", ""]
        for idx, name in enumerate(ACCOUNTS):
            lines.extend([
                name.upper(),
                f"🎬 Yayın: {idx}/8 ⚠️",
                f"📈 Bugün: Kısmi: +{idx + 11}",
                f"👀 Genel: Kısmi: {123456 + idx}",
            ])
            lines.extend(["  Instagram: Yayın hata ayrıntıları ... " + "⛔" * 80] * 20)
            lines.append("")
        lines.extend([
            "🏆 TÜM HESAPLARIN TOPLAMI",
            "🎯 Video hedefi: 32",
            "📈 BUGÜNKÜ TOPLAM: Kısmi: +432",
            "👀 GENEL TOPLAM: Kısmi: 4.000.000",
            "🚨 Yayın hatası: 3",
            "🗄️ Geçmiş: ⚠️ Drive arşivi kaydedilemedi",
            "⚠️ EKSİK VERİ / İZİN:",
        ])
        lines.extend(["• HTTP 403 " + "⛔" * 100] * 100)
        return "\n".join(lines)

    def test_long_report_preserves_all_six_daily_and_lifetime_totals(self):
        original = self.make_long_report()
        self.assertGreater(len(original.encode("utf-8")), 4096)
        output = compact_phone_report(original, ACCOUNTS)
        self.assertLessEqual(len(output.encode("utf-8")), PHONE_BODY_LIMIT)
        for idx, name in enumerate(ACCOUNTS):
            self.assertIn(name.upper(), output)
            self.assertIn(f"📈 Bugün: Kısmi: +{idx + 11}", output)
            self.assertIn(f"👀 Genel: Kısmi: {123456 + idx}", output)
        self.assertIn("📈 BUGÜNKÜ TOPLAM: Kısmi: +432", output)
        self.assertIn("👀 GENEL TOPLAM: Kısmi: 4.000.000", output)
        self.assertIn("⚠️ Eksik veri", output)
        self.assertNotIn("⛔" * 80, output)

    def test_short_report_is_preserved_exactly(self):
        original = "🌙 Rapor\n👀 Genel: 2.569"
        self.assertEqual(compact_phone_report(original, ACCOUNTS), original)

    def test_delayed_measurement_explanation_survives_phone_compaction(self):
        timing = ("🕒 Ölçüm: 27.10.2026 00:18 TRT\n"
                  "⏰ Gecikmeli ölçüm: 27.10.2026 00:18 TRT.\n"
                  "⚠️ Gece yarısından sonra toplandı: günlük izlenme farkı N/A; "
                  "genel görüntülenme ölçüm anındaki değeridir.")
        original = self.make_long_report().replace("\n", "\n" + timing + "\n", 1)
        output = compact_phone_report(original, ACCOUNTS)
        self.assertIn(timing, output)
        self.assertLessEqual(len(output.encode("utf-8")), PHONE_BODY_LIMIT)
        for name in ACCOUNTS:
            self.assertIn(name.upper(), output)

    def test_missing_daily_account_line_never_produces_misleading_summary(self):
        report = self.make_long_report().replace("📈 Bugün: Kısmi: +11", "Günlük veri yok")
        with self.assertRaisesRegex(ValueError, "daily account figure"):
            compact_phone_report(report, ACCOUNTS)

    def test_byte_limit_counts_utf8_not_character_count(self):
        report = self.make_long_report()
        result = compact_phone_report(report, ACCOUNTS)
        self.assertLessEqual(len(result.encode("utf-8")), PHONE_BODY_LIMIT)

    def test_compaction_preserves_active_connection_status_and_expiry_unknown(self):
        report = self.make_long_report() + "\n🔐 Bağlantı/token özeti (API okuması; yayın yetkisi ayrıca doğrulanır):\n"
        report += "\n".join(f"• {name}: Facebook=VERIFIED_WORKING; Instagram=VERIFIED_WORKING; Threads=ACTION_REQUIRED; token expiry=UNKNOWN"
                             for name in ACCOUNTS)
        report += "\nToken bitişi yalnız API açık tarih verdiğinde gösterilir; paylaşım yetkisi bu raporda test edilmez."
        compact = compact_phone_report(report, ACCOUNTS)
        self.assertIn("🔐 Bağlantı/token özeti", compact)
        self.assertIn("🐧 Beyinsiz Penguen: Facebook=VERIFIED_WORKING; Instagram=VERIFIED_WORKING; Threads=ACTION_REQUIRED; token expiry=UNKNOWN", compact)
        self.assertIn("Token bitişi yalnız API açık tarih verdiğinde", compact)
        self.assertLessEqual(len(compact.encode("utf-8")), PHONE_BODY_LIMIT)

    def test_current_report_token_terminator_does_not_absorb_health_section(self):
        report = self.make_long_report() + "\n🔐 Bağlantı/token özeti (API okuması; yayın yetkisi ayrıca doğrulanır):\n"
        report += "\n".join(f"• {name}: Facebook=BLOCKED; Instagram=VERIFIED_WORKING; Threads=NOT_TESTED; token expiry=UNKNOWN" for name in ACCOUNTS)
        report += "\nBitiş tarihi yalnız API açık tarih verdiğinde gösterilir; yayın yetkisi bu raporda test edilmez.\n\n"
        report += "🔎 ETKİLEŞİM SAĞLIK DENETİMİ\n" + ("• uzun sağlık ayrıntısı " + "⚠️" * 80 + "\n") * 20
        compact = compact_phone_report(report, ACCOUNTS)
        self.assertLessEqual(len(compact.encode("utf-8")), PHONE_BODY_LIMIT)
        self.assertIn("Bitiş tarihi yalnız API açık tarih verdiğinde", compact)
        self.assertIn("Facebook=BLOCKED; Instagram=VERIFIED_WORKING", compact)
        self.assertNotIn("ETKİLEŞİM SAĞLIK DENETİMİ", compact)
        for name in ACCOUNTS:
            self.assertIn(name.upper(), compact)

    def test_token_section_blank_boundary_survives_unknown_terminator(self):
        report = self.make_long_report() + "\n🔐 Bağlantı/token özeti:\n• Account: token expiry=UNKNOWN\n\n" + "⚠️" * 2000
        compact = compact_phone_report(report, ACCOUNTS)
        self.assertIn("token expiry=UNKNOWN", compact)
        self.assertLessEqual(len(compact.encode("utf-8")), PHONE_BODY_LIMIT)


if __name__ == "__main__":
    unittest.main()
