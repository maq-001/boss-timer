import unittest

import boss_timer_final as timer


class AnnouncementOcrTests(unittest.TestCase):
    def setUp(self):
        self.app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        self.app.bosses = ["Golden Thief Bug"]

    def test_wide_announcement_crop_excludes_side_hud(self):
        self.assertEqual(
            timer.announcement_ocr_crop_bounds(1920, 1080),
            (480, 0, 1440, 1080),
        )
        self.assertEqual(
            timer.announcement_ocr_crop_bounds(800, 600),
            (0, 0, 800, 600),
        )

    def test_stacked_normal_and_pk_banners_are_parsed_separately(self):
        normal_banner = (
            "[Scouting Team Report] Breaking news! Golden Thief Bug, the "
            "strongest boss in Normal, has been defeated by adventurers."
        )
        pk_banner = (
            "[Scouting Team Report] Breaking news! Golden Thief Bug, the "
            "strongest boss in PYP, has been defeated by adventurers."
        )
        stacked = normal_banner + "\n" + pk_banner

        self.assertIsNone(self.app.parse_announcement(stacked))
        self.assertEqual(
            self.app.parse_announcements(stacked),
            [
                ("Golden Thief Bug", "normal"),
                ("Golden Thief Bug", "pk"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
