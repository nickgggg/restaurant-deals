from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

from crawler import cache_logos, crawl_deals, discover_restaurants, extract_with_gemini, resolve_reports


class LogoCacheTests(unittest.TestCase):
    def test_icon_candidates_prefer_semantic_logo_over_touch_icon(self) -> None:
        page = """
            <link rel="icon" href="/favicon-32.png" sizes="32x32">
            <link rel="apple-touch-icon" href="/touch.png" sizes="180x180">
            <header><img class="site-logo" src="/actual-logo.png" alt="Example logo"></header>
        """

        candidates = cache_logos.icon_candidates("https://example.com/menu", page)

        self.assertEqual(candidates[0], "https://example.com/actual-logo.png")
        self.assertEqual(candidates[-1], "https://example.com/favicon.ico")

    def test_icon_candidates_reject_obvious_utility_artwork(self) -> None:
        page = """
            <meta property="og:image" content="/table-setting.jpg">
            <img class="logo" src="/images/qrcode-logo.png" alt="Order QR logo">
            <img class="brand-logo" src="/images/restaurant-logo.png" alt="Restaurant logo">
        """

        candidates = cache_logos.icon_candidates("https://example.com/", page)

        self.assertEqual(candidates[0], "https://example.com/images/restaurant-logo.png")
        self.assertFalse(any("qr" in url or "table-setting" in url for url in candidates))

    def test_image_extension_uses_file_signature(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + b"x" * 40

        self.assertEqual(cache_logos.image_extension(png, "application/octet-stream"), "png")
        self.assertIsNone(cache_logos.image_extension(b"not an image", "text/html"))

    def test_brand_background_uses_published_theme_color(self) -> None:
        page = '<meta name="theme-color" content="#09A1BF">'

        self.assertEqual(cache_logos.brand_background("https://example.com/", page), "#09a1bf")

    def test_brand_background_rejects_near_white_and_unsafe_css(self) -> None:
        self.assertIsNone(cache_logos.brand_background("https://example.com/", '<meta name="theme-color" content="#fff">'))
        self.assertIsNone(cache_logos.normalize_brand_color("url(javascript:alert(1))"))

    def test_brand_background_uses_verified_site_fallback(self) -> None:
        self.assertEqual(cache_logos.brand_background("https://beachwoodpizza.com/", ""), "#09a1bf")


class SourceDiscoveryTests(unittest.TestCase):
    def test_city_catalog_refills_queue_once_and_respects_cell_budget(self) -> None:
        config = discover_restaurants.load_json(discover_restaurants.CONFIG_PATH, {})
        existing = {"area_status": {area["city"]: {"status": "active"} for area in config["areas"]}}
        catalog = {"features": [
            {"attributes": {"BASENAME": "Huntington Beach", "INTPTLAT": "33.70", "INTPTLON": "-117.99"}},
            {"attributes": {"BASENAME": "Outside", "INTPTLAT": "34.01", "INTPTLON": "-117.99"}},
            {"attributes": {"BASENAME": "Stanton", "INTPTLAT": "33.80", "INTPTLON": "-117.99"}},
        ]}
        with patch.object(discover_restaurants, "urlopen") as request:
            request.return_value.__enter__.return_value.read.return_value = json.dumps(catalog)
            discover_restaurants.extend_area_queue(config, existing)
        area, = existing["automatic_areas"]
        self.assertEqual(area["city"], "Stanton")
        self.assertLessEqual(len(discover_restaurants.grid_points(config, [area])), config["max_map_cells_per_area"])

        fresh_config = discover_restaurants.load_json(discover_restaurants.CONFIG_PATH, {})
        with patch.object(discover_restaurants, "next_catalog_area") as fetch:
            discover_restaurants.extend_area_queue(fresh_config, existing)
        fetch.assert_not_called()
        self.assertIn(area, fresh_config["areas"])

    def test_places_rescan_retains_previously_discovered_links(self) -> None:
        old = {"place_id": "1", "name": "Grill", "address": "Main", "website_url": "https://example.com",
               "specials_pages": [{"url": "https://example.com/specials"}]}
        refreshed = {**old, "specials_pages": []}
        kept = {**old, "place_id": "2"}
        merged = discover_restaurants.retain_restaurant_inventory([old, kept], {"1": refreshed})
        self.assertEqual(len(merged), 2)
        self.assertEqual(refreshed["specials_pages"], old["specials_pages"])

    def test_rendered_navigation_recovers_specials_routes(self) -> None:
        rendered = """
            <html><body>
              <a href="/weekday-lunch">Weekday Lunch</a>
              <a href="/dailyspecials">Daily Specials</a>
            </body></html>
        """
        with (
            patch.object(discover_restaurants, "fetch_homepage", return_value="<html></html>"),
            patch.object(discover_restaurants, "render_page", return_value=rendered),
            patch.object(discover_restaurants, "sitemap_urls", return_value=[]),
        ):
            pages = discover_restaurants.discover_specials_pages({"website_url": "https://example.com/"})

        by_url = {page["url"]: page for page in pages}
        expected = {"https://example.com/weekday-lunch", "https://example.com/dailyspecials"}
        self.assertTrue(expected.issubset(by_url))
        self.assertTrue(all(by_url[url]["discovered_via"] == "site_link" for url in expected))

    def test_sitemap_finds_specials_pages(self) -> None:
        sitemap = """
            <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
              <url><loc>https://example.com/menu</loc></url>
              <url><loc>https://example.com/happy-hour</loc></url>
              <url><loc>https://example.com/weekday-specials</loc></url>
            </urlset>
        """
        with patch.object(discover_restaurants, "fetch_homepage", side_effect=lambda url: sitemap if "sitemap" in url else ""):
            urls = discover_restaurants.sitemap_urls("https://example.com/")

        self.assertEqual(urls, ["https://example.com/happy-hour", "https://example.com/weekday-specials"])


class AreaQueueTests(unittest.TestCase):
    def queue_fixture(self) -> tuple[dict, dict]:
        config = {
            "queue_activation_days": 7,
            "area_refresh_days": 35,
            "max_areas_per_run": 1,
            "areas": [
                {"city": "Costa Mesa"},
                {"city": "Westminster"},
            ],
        }
        existing = {
            "area_status": {
                "Costa Mesa": {
                    "status": "active",
                    "activated_at": "2026-09-10T16:26:21Z",
                    "last_refreshed": "2026-09-10T16:26:21Z",
                },
                "Westminster": {
                    "status": "queued",
                    "activated_at": None,
                    "last_refreshed": None,
                },
            }
        }
        return config, existing

    def test_city_activates_anytime_on_its_scheduled_day(self) -> None:
        config, existing = self.queue_fixture()
        before_exact_timestamp = datetime(2026, 9, 17, 14, 37, tzinfo=timezone.utc)

        with patch.object(discover_restaurants, "utc_now", return_value=before_exact_timestamp):
            selected, _ = discover_restaurants.select_areas(config, existing, force=False)

        self.assertEqual([area["city"] for area in selected], ["Westminster"])

    def test_city_stays_queued_before_its_scheduled_day(self) -> None:
        config, existing = self.queue_fixture()
        day_before = datetime(2026, 9, 16, 23, 59, tzinfo=timezone.utc)

        with patch.object(discover_restaurants, "utc_now", return_value=day_before):
            selected, _ = discover_restaurants.select_areas(config, existing, force=False)

        self.assertEqual(selected, [])


class ExtractionTests(unittest.TestCase):
    def test_generation_config_uses_supported_thinking_level_without_sampling_overrides(self) -> None:
        config = extract_with_gemini.generation_config({"type": "object"})

        self.assertEqual(config["thinkingConfig"], {"thinkingLevel": "minimal"})
        for deprecated in ("temperature", "topP", "topK", "thinkingBudget"):
            self.assertNotIn(deprecated, config)

    def test_validation_rejects_plain_package_pricing_but_keeps_scheduled_special(self) -> None:
        package = "Family Package 2 for $90 serving 5-6 people"
        scheduled = "$6 beers every Tuesday"
        raw = {
            "deals": [
                {
                    "summary": package,
                    "details": [],
                    "applies_days": [],
                    "applies_month_days": [],
                    "time_window": "",
                    "categories": ["food"],
                    "valid_through": "",
                    "evidence": [package],
                    "confidence": 0.96,
                },
                {
                    "summary": scheduled,
                    "details": [],
                    "applies_days": ["tuesday"],
                    "applies_month_days": [],
                    "time_window": "",
                    "categories": ["drink"],
                    "valid_through": "",
                    "evidence": [scheduled],
                    "confidence": 0.96,
                },
            ]
        }

        accepted, rejected = extract_with_gemini.validate_deals(raw, f"{package}\n{scheduled}")

        self.assertEqual([deal["summary"] for deal in accepted], [scheduled])
        self.assertEqual(rejected, [package])

    def test_validation_keeps_explicit_only_price_offer(self) -> None:
        offer = "Lunch or dinner for just $1.99"
        raw = {
            "deals": [{
                "summary": offer,
                "details": [],
                "applies_days": [],
                "applies_month_days": [],
                "time_window": "",
                "categories": ["food"],
                "valid_through": "",
                "evidence": [offer],
                "confidence": 0.96,
            }]
        }

        accepted, rejected = extract_with_gemini.validate_deals(raw, offer)

        self.assertEqual([deal["summary"] for deal in accepted], [offer])
        self.assertEqual(rejected, [])

    def test_visual_assets_prioritize_specials_images_and_pdfs(self) -> None:
        page = """
            <html><body>
              <img src="/logo.png" alt="Restaurant logo" width="80" height="80">
              <img src="/images/tuesday-specials.jpg" alt="Tuesday specials" width="1200" height="1600">
              <a href="/menus/happy-hour.pdf">Happy hour menu</a>
            </body></html>
        """
        assets = extract_with_gemini.visual_asset_candidates("https://example.com/specials", page)

        self.assertEqual(assets[0]["url"], "https://example.com/menus/happy-hour.pdf")
        self.assertEqual(assets[1]["url"], "https://example.com/images/tuesday-specials.jpg")
        self.assertLess(assets[-1]["score"], assets[1]["score"])

    def test_direct_specials_image_enters_visual_queue_without_html_fetch(self) -> None:
        url = "https://example.com/uploads/weekday-specials.jpg"
        candidate = {
            "key": "direct-image",
            "restaurant": {"name": "Example Grill", "city": "Huntington Beach"},
            "page": {"url": url, "confidence": "high"},
        }

        with patch.object(extract_with_gemini, "fetch_page") as fetch_page:
            fetched = extract_with_gemini.fetch_candidate(candidate)

        fetch_page.assert_not_called()
        self.assertFalse(fetched["needs_render"])
        self.assertEqual(fetched["fetch_mode"], "visual_candidate")
        self.assertEqual(fetched["asset_candidates"][0]["url"], url)

    def test_browser_render_queue_rotates_by_day(self) -> None:
        candidates = [
            {
                "key": str(index),
                "restaurant": {"name": f"Restaurant {index:02d}"},
                "page": {"url": f"https://example.com/{index}", "confidence": "high"},
            }
            for index in range(10)
        ]

        first = extract_with_gemini.rotating_render_queue(candidates, date(2026, 10, 1))
        second = extract_with_gemini.rotating_render_queue(candidates, date(2026, 10, 2))

        self.assertEqual({item["key"] for item in first}, {item["key"] for item in second})
        self.assertNotEqual([item["key"] for item in first[:4]], [item["key"] for item in second[:4]])

    def test_visual_cache_requires_matching_asset_hash(self) -> None:
        previous = {
            "visual_hash": "same",
            "visual_status": "verified",
            "status": "ok",
            "extraction_version": extract_with_gemini.EXTRACTION_VERSION,
        }

        self.assertTrue(extract_with_gemini.reusable_visual_page("same", previous))
        self.assertFalse(extract_with_gemini.reusable_visual_page("changed", previous))
        self.assertFalse(
            extract_with_gemini.reusable_visual_page(
                "same",
                {**previous, "extraction_version": extract_with_gemini.EXTRACTION_VERSION - 1},
            )
        )

    def test_market_broiler_price_tiers_share_one_schedule(self) -> None:
        schedule = "MON-FRI 3-6:30 SAT + SUN 1-5"
        deals = []
        for price, categories, details in (
            ("$8", ["food", "drink"], ["Sashimi Scallops", "Parmesan Garlic Fries"]),
            ("$10", ["drink"], ["Classic Margarita", "American Mule", "Offered in designated bar areas only"]),
            ("$11", ["food", "drink"], ["Coconut Shrimp", "Lemon Drop"]),
            ("$13", ["food", "drink"], ["California Roll", "Smokin' Old Fashioned"]),
        ):
            deals.append(
                {
                    "summary": f"{price} Social Hour Food and Drinks",
                    "details": details,
                    "applies_days": extract_with_gemini.DAYS if price == "$8" else [],
                    "applies_month_days": [],
                    "time_window": None,
                    "categories": categories,
                    "valid_through": None,
                    "source_evidence": [schedule] if price == "$8" else [price.removeprefix("$"), details[0]],
                    "ai_confidence": 0.95,
                }
            )

        grouped = extract_with_gemini.consolidate_related_deals(deals)

        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["summary"], "$8-$13 Social Hour")
        self.assertEqual(grouped[0]["applies_days"], extract_with_gemini.DAYS)
        self.assertEqual(grouped[0]["time_window"], "Mon-Fri 3pm-6:30pm; Sat-Sun 1pm-5pm")
        self.assertEqual(len(grouped[0]["details"]), 5)
        self.assertTrue(grouped[0]["details"][0].startswith("$8:"))
        self.assertEqual(grouped[0]["details"][-1], "Offered in designated bar areas only")

    def test_bare_hour_range_counts_as_time_when_attached_to_days(self) -> None:
        self.assertTrue(extract_with_gemini.evidence_has_time(["MON-FRI 3-6:30"]))
        self.assertFalse(extract_with_gemini.evidence_has_time(["Choose any 3-6 appetizers"]))

    def test_social_hour_uses_the_happy_hour_filter(self) -> None:
        self.assertIn("happy_hour", crawl_deals.detect_tags("$8-$13 Social Hour"))

    def test_offer_value_uses_price_from_verified_headline(self) -> None:
        deal = {
            "summary": "Red Hour Happy Hour with $10 cocktails and $10 bites",
            "details": ["Bar only"],
            "source_evidence": [],
        }

        self.assertEqual(crawl_deals.offer_value_label(deal), "$10")

    def test_offer_value_ignores_comparison_price(self) -> None:
        deal = {
            "summary": "Thursday $7 Smash Burger (regularly $18)",
            "details": [],
            "source_evidence": [],
        }

        self.assertEqual(crawl_deals.offer_value_label(deal), "$7")

    def test_offer_value_normalizes_ranges_and_ratios(self) -> None:
        ranged = {
            "summary": "Happy Hour: Pizza, Appetizers, Drinks $4.00 to $8.00",
            "details": [],
            "source_evidence": [],
        }
        ratio = {
            "summary": "2-for-1 Happy Hour on regular-priced drinks",
            "details": [],
            "source_evidence": [],
        }
        half_price = {
            "summary": "Half-Priced Drinks",
            "details": [],
            "source_evidence": [],
        }

        self.assertEqual(crawl_deals.offer_value_label(ranged), "$4-$8")
        self.assertEqual(crawl_deals.offer_value_label(ratio), "2-for-1")
        self.assertEqual(crawl_deals.offer_value_label(half_price), "50% off")

    def test_offer_value_preserves_fractional_currency_precision(self) -> None:
        deal = {
            "summary": "$4.20 pints and $6 cocktails",
            "details": [],
            "source_evidence": [],
        }

        self.assertEqual(crawl_deals.offer_value_label(deal), "$4.20-$6")

    def test_visual_queue_rotates_oldest_checked_pages_first(self) -> None:
        old = {
            "restaurant": {"name": "Old", "city": "Huntington Beach"},
            "page": {"url": "https://example.com/old", "confidence": "high"},
            "asset_candidates": [{"url": "https://example.com/old.jpg", "score": 5}],
            "last_visual_check": "2026-09-01T12:00:00Z",
        }
        recent = {
            "restaurant": {"name": "Recent", "city": "Huntington Beach"},
            "page": {"url": "https://example.com/recent", "confidence": "high"},
            "asset_candidates": [{"url": "https://example.com/recent.jpg", "score": 20}],
            "last_visual_check": "2026-09-15T12:00:00Z",
        }

        self.assertEqual(sorted([recent, old], key=extract_with_gemini.visual_priority)[0], old)

    def test_grouped_tier_details_remove_repeated_prices(self) -> None:
        deal = {
            "summary": "$8-$13 Social Hour",
            "details": ["$8: $8 Parmesan Garlic Fries; $8 Buffalo Cauliflower"],
            "applies_days": [],
            "source_evidence": [],
        }

        self.assertEqual(
            extract_with_gemini.consolidate_related_deals([deal])[0]["details"],
            ["$8: Parmesan Garlic Fries; Buffalo Cauliflower"],
        )

    def test_validity_does_not_repeat_days_already_in_schedule(self) -> None:
        schedule = "Mon-Fri 3pm-6:30pm; Sat-Sun 1pm-5pm"
        self.assertEqual(crawl_deals.validity_for(crawl_deals.DAYS, schedule), schedule)

    def test_visual_assets_deduplicate_identical_image_variants(self) -> None:
        item = {
            "page": {"url": "https://example.com/specials"},
            "asset_candidates": [
                {"url": "https://example.com/specials.jpg"},
                {"url": "https://example.com/specials.jpg?format=100w"},
                {"url": "https://example.com/happy-hour.jpg"},
            ],
        }

        def fake_fetch(candidate, _page_url):
            duplicate = "specials.jpg" in candidate["url"]
            return {
                "url": candidate["url"],
                "mime_type": "image/jpeg",
                "byte_size": 10_000,
                "content_hash": "same" if duplicate else "different",
                "data": "encoded",
            }

        with patch.object(extract_with_gemini, "fetch_visual_asset", side_effect=fake_fetch):
            assets = extract_with_gemini.fetch_visual_assets(item)

        self.assertEqual([asset["content_hash"] for asset in assets], ["same", "different"])

    def test_visual_queue_prioritizes_strong_asset_signals(self) -> None:
        generic = {
            "restaurant": {"name": "Alpha", "city": "Huntington Beach"},
            "page": {"url": "https://example.com/menu", "confidence": "high"},
            "asset_candidates": [{"url": "https://example.com/photo.jpg", "score": 1}],
        }
        specials = {
            "restaurant": {"name": "Zulu", "city": "Huntington Beach"},
            "page": {"url": "https://example.com/specials", "confidence": "high"},
            "asset_candidates": [{"url": "https://example.com/weekday-specials.jpg", "score": 15}],
        }

        self.assertEqual(sorted([generic, specials], key=extract_with_gemini.visual_priority)[0], specials)

    def test_visual_queue_spreads_calls_across_restaurants(self) -> None:
        candidates = []
        for restaurant, score in (("Alpha", 20), ("Alpha", 19), ("Bravo", 18), ("Charlie", 17), ("Delta", 16)):
            candidates.append(
                {
                    "restaurant": {"name": restaurant, "city": "Huntington Beach"},
                    "page": {"url": f"https://example.com/{restaurant}/{score}", "confidence": "high"},
                    "asset_candidates": [{"url": f"https://example.com/{score}.jpg", "score": score}],
                }
            )

        selected = extract_with_gemini.select_visual_pages(candidates)[:4]

        self.assertEqual([item["restaurant"]["name"] for item in selected], ["Alpha", "Bravo", "Charlie", "Delta"])

    def test_visual_asset_urls_are_unescaped_and_encoded(self) -> None:
        page = '<img src="\\/\\/cdn.example.com/Happy Hour Menu.jpg" alt="Happy hour specials">'

        assets = extract_with_gemini.visual_asset_candidates("https://example.com/specials", page)

        self.assertEqual(assets[0]["url"], "https://cdn.example.com/Happy%20Hour%20Menu.jpg")

    def test_visual_deals_require_higher_confidence(self) -> None:
        raw = {
            "deals": [
                {
                    "summary": "$5 Taco Tuesday",
                    "details": ["Tacos are $5"],
                    "applies_days": ["tuesday"],
                    "applies_month_days": [],
                    "time_window": "",
                    "categories": ["food"],
                    "valid_through": "",
                    "evidence": ["Tuesday tacos are $5"],
                    "confidence": 0.88,
                }
            ]
        }
        accepted, rejected = extract_with_gemini.validate_deals(
            raw,
            "Tuesday tacos are $5",
            min_confidence=0.9,
        )

        self.assertEqual(accepted, [])
        self.assertEqual(rejected, ["$5 Taco Tuesday"])

    def test_report_fields_remove_placeholder_comments(self) -> None:
        body = """### Restaurant
Example Grill

### City
Huntington Beach

### Details
<!-- Placeholder --> Actual weekday price is $8.
"""
        fields = extract_with_gemini.report_fields(body)
        self.assertEqual(fields["restaurant"], "Example Grill")
        self.assertEqual(fields["details"], "Actual weekday price is $8.")

    def test_source_url_rejects_local_addresses(self) -> None:
        self.assertTrue(extract_with_gemini.safe_source_url("https://example.com/specials"))
        self.assertFalse(extract_with_gemini.safe_source_url("http://localhost/specials"))
        self.assertFalse(extract_with_gemini.safe_source_url("file:///tmp/specials"))

    def test_expiration_dates_are_parsed(self) -> None:
        self.assertEqual(extract_with_gemini.parse_date("2026-09-14"), date(2026, 9, 14))
        self.assertIsNone(extract_with_gemini.parse_date("not-a-date"))

    def test_reported_pages_are_first_in_candidate_queue(self) -> None:
        inventory = {
            "restaurants": [
                {
                    "place_id": "place-1",
                    "name": "Example Grill",
                    "city": "Huntington Beach",
                    "business_status": "OPERATIONAL",
                    "specials_pages": [{"url": "https://example.com/specials", "confidence": "high"}],
                }
            ]
        }
        reported = {
            "restaurant": inventory["restaurants"][0],
            "page": {"url": "https://example.com/reported", "confidence": "reported", "report_issue": 12},
        }
        with patch.object(extract_with_gemini, "reported_pages", return_value=[reported]):
            candidates = extract_with_gemini.candidate_pages(inventory)

        candidates.sort(key=extract_with_gemini.priority)
        self.assertEqual(candidates[0]["page"]["url"], "https://example.com/reported")

    def test_new_report_rechecks_an_unchanged_cached_page(self) -> None:
        item = {"content_hash": "same", "page": {"report_issue": 12}}
        cached = {"content_hash": "same", "status": "no_deals", "page": {}}
        processed = {"content_hash": "same", "status": "no_deals", "page": {"report_issue": 12}}

        self.assertFalse(extract_with_gemini.reusable_page(item, cached))
        self.assertTrue(extract_with_gemini.reusable_page(item, processed))


class ReportResolutionTests(unittest.TestCase):
    def test_published_resolution_requires_exact_active_restaurant_source_and_city(self) -> None:
        extractions = {
            "pages": [{
                "status": "ok",
                "deals": [{"summary": "$5 tacos"}],
                "page": {"url": "http://www.example.com/specials/", "report_issue": 42},
                "restaurant": {"name": "Example Grill", "city": "Huntington Beach"},
            }]
        }
        feed = {
            "deals": [{
                "status": "active",
                "source_url": "https://example.com/specials",
                "restaurant": "Example Grill",
                "city": "Huntington Beach",
            }]
        }

        resolutions = resolve_reports.published_resolutions(extractions, feed)

        self.assertEqual(resolutions[0]["issue_number"], 42)
        self.assertEqual(resolutions[0]["deal_count"], 1)

    def test_published_resolution_rejects_stale_or_different_source(self) -> None:
        extractions = {
            "pages": [{
                "status": "ok",
                "deals": [{"summary": "$5 tacos"}],
                "page": {"url": "https://example.com/specials", "report_issue": 42},
                "restaurant": {"name": "Example Grill", "city": "Huntington Beach"},
            }]
        }
        feed = {
            "deals": [
                {
                    "status": "stale",
                    "source_url": "https://example.com/specials",
                    "restaurant": "Example Grill",
                    "city": "Huntington Beach",
                },
                {
                    "status": "active",
                    "source_url": "https://example.com/menu",
                    "restaurant": "Example Grill",
                    "city": "Huntington Beach",
                },
            ]
        }

        self.assertEqual(resolve_reports.published_resolutions(extractions, feed), [])

    def test_report_fields_identify_missing_deal_type(self) -> None:
        fields = resolve_reports.report_fields("""### What needs attention?
Missing deal

### Details
Tuesday tacos are missing.
""")

        self.assertEqual(fields["what needs attention?"], "Missing deal")


class EventSourceDiscoveryTests(unittest.TestCase):
    def test_official_event_link_only_promoted_when_page_has_a_deal(self) -> None:
        home = "https://example.com/"
        homepage = '<a href="/weekly">Event Calendar</a><a href="/shows">Weekly Events</a>'
        pages = {home: homepage, home + "weekly": "<p>Happy hour: $12 food Tue–Sun</p>",
                 home + "shows": "<p>Friday concert and art show</p>"}
        with patch.object(discover_restaurants, "fetch_homepage", side_effect=lambda url: pages.get(url, "")), \
             patch.object(discover_restaurants, "sitemap_urls", return_value=[]), \
             patch.object(discover_restaurants, "render_page", return_value=""):
            found = discover_restaurants.discover_specials_pages({"website_url": home})
        self.assertEqual([(item["url"], item["discovered_via"]) for item in found],
                         [(home + "weekly", "event_link")])


class OfferPauseTests(unittest.TestCase):
    notice = "Wine Wednesday and Martini Thursday are excluded from the holiday season, which runs from November 24, 2026, to January 1, 2027."
    expected = [{"start": "2026-11-24", "end": "2027-01-01"}]

    def test_dates_require_positive_pause_evidence_and_a_year(self) -> None:
        self.assertEqual(extract_with_gemini.pause_dates(self.notice), ("2026-11-24", "2027-01-01"))
        self.assertEqual(extract_with_gemini.pause_dates("Paused Dec 24th through Jan 2, 2027"), ("2026-12-24", "2027-01-02"))
        self.assertEqual(extract_with_gemini.pause_dates("Not available 2026-12-24–2026-12-26"), ("2026-12-24", "2026-12-26"))
        for notice in (
            "Valid Dec 24, 2026 through Dec 31, 2026",
            "Paused Dec 24 through Jan 2",
            "Paused February 30, 2026 to March 1, 2026",
            "May be paused Nov 24, 2026 through Jan 1, 2027",
        ):
            self.assertIsNone(extract_with_gemini.pause_dates(notice))

    def test_extraction_keeps_offer_scope_and_exports_pause_without_expiry(self) -> None:
        def raw(label, proof, day, attached_label=None):
            return {
                "summary": label, "evidence": [proof], "applies_days": [day],
                "categories": ["drink"], "confidence": 0.96,
                "pauses": [{"offer_label": attached_label or label, "notice": self.notice}],
                "valid_through": "2027-01-01" if not attached_label else "",
            }

        proofs = ["Wine Wednesday: 50% off bottles", "Martini Thursday: $12 specials",
                  "Happy Hour: $12 food and drinks Tuesday to Sunday"]
        context = "\n".join([*proofs, self.notice])
        candidates = [
            raw("Wine Wednesday", proofs[0], "wednesday"),
            raw("Martini Thursday", proofs[1], "thursday"),
            raw("Happy Hour", proofs[2], "thursday", attached_label="Wine Wednesday"),
        ]
        with patch("crawler.extract_with_gemini.date") as dates:
            dates.today.return_value = date(2027, 1, 2)
            dates.fromisoformat.side_effect = date.fromisoformat
            deals, rejected = extract_with_gemini.validate_deals({"deals": candidates}, context)
        self.assertEqual(rejected, [])
        source = crawl_deals.Source("Example Grill", "Huntington Beach", "https://example.com/weekly")
        now = datetime(2027, 1, 2, tzinfo=timezone.utc)
        published = [crawl_deals.build_static_deal(source, deal, now, {}) for deal in deals]
        self.assertEqual([deal["pauses"] for deal in published], [self.expected, self.expected, []])
        self.assertFalse(any(crawl_deals.offer_expired(deal, now.date()) for deal in published))
        self.assertEqual(extract_with_gemini.validate_deals({"deals": candidates}, "\n".join(proofs))[0][0]["pauses"], [])

    def test_duplicate_keeps_pause_but_different_weekday_does_not_inherit_it(self) -> None:
        base = {"restaurant": "Example", "city": "Huntington Beach", "summary": "Half-price wine", "status": "active"}
        normal = {**base, "id": "a", "applies_days": ["wednesday"], "details": ["All bottles on the main list"]}
        paused = {**base, "id": "b", "applies_days": ["wednesday"], "pauses": self.expected}
        other = {**base, "id": "c", "applies_days": ["friday"]}
        merged, _ = crawl_deals.merge_duplicate_deals([normal, paused, other])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["pauses"], self.expected)
        self.assertEqual(merged[1]["id"], "c")

    def test_legacy_crawl_does_not_publish_notice_as_deal(self) -> None:
        source = crawl_deals.Source("Example Grill", "Huntington Beach", "https://example.com/weekly")
        page = f"<h2>Wine Wednesday — All Day!</h2><p>50% off bottled wine</p><p>{self.notice}</p><h2>$12 Happy Hour</h2><p>Food and drinks Tuesday to Sunday</p>"
        with patch("crawler.crawl_deals.fetch_html", return_value=page):
            deals, _ = crawl_deals.crawl_source(source, datetime(2026, 12, 11, tzinfo=timezone.utc), {})
        self.assertEqual(next(deal for deal in deals if deal["summary"].startswith("Wine Wednesday"))["pauses"], self.expected)
        self.assertEqual(next(deal for deal in deals if deal["summary"] == "$12 Happy Hour")["pauses"], [])
        self.assertFalse(any("are excluded" in deal["summary"] for deal in deals))

    def test_event_calendar_cannot_bypass_structured_validation(self) -> None:
        url = "https://example.com/events"
        inventory = [{
            "name": "Example Grill", "city": "Huntington Beach", "business_status": "OPERATIONAL",
            "website_url": "https://example.com/",
            "specials_pages": [{"url": url, "publish": True, "confidence": "high", "discovered_via": "event_link"}],
        }]
        with patch.object(crawl_deals, "load_restaurant_inventory", return_value=inventory), \
             patch.object(crawl_deals, "load_ai_sources", return_value=[]):
            self.assertNotIn(url, [source.url for source in crawl_deals.load_sources()])
        verified = [{"name": "Example Grill", "city": "Huntington Beach", "url": url,
                     "options": {"static_deals": [{"summary": "Happy Hour"}], "ai_extracted": True}}]
        with patch.object(crawl_deals, "load_restaurant_inventory", return_value=inventory), \
             patch.object(crawl_deals, "load_ai_sources", return_value=verified):
            self.assertIn(url, [source.url for source in crawl_deals.load_sources()])

    def test_old_cache_only_refreshes_text_with_a_verified_dated_break(self) -> None:
        previous = {"status": "ok", "content_hash": "x", "extraction_version": 5}
        item = {"page": {}, "content_hash": "x", "context": self.notice}
        self.assertFalse(extract_with_gemini.reusable_page(item, previous))
        self.assertTrue(extract_with_gemini.reusable_page({**item, "context": "Regular daily specials"}, previous))


class DealHistoryTests(unittest.TestCase):
    def test_expiration_is_inclusive_and_ignores_unknown_dates(self) -> None:
        today = date(2026, 12, 5)
        self.assertTrue(crawl_deals.offer_expired({"valid_through": "2026-12-04"}, today))
        self.assertFalse(crawl_deals.offer_expired({"valid_through": "2026-12-05"}, today))
        self.assertFalse(crawl_deals.offer_expired({"valid_through": "unknown"}, today))

    def deal(self, deal_id: str, summary: str, status: str, source: str = "https://example.com/specials") -> dict:
        return {
            "id": deal_id,
            "restaurant": "Example Grill",
            "city": "Huntington Beach",
            "source_url": source,
            "summary": summary,
            "status": status,
            "first_seen": "2026-09-01T12:00:00Z",
            "last_seen": "2026-09-14T12:00:00Z",
        }

    def test_price_tiers_share_a_stable_promotion_signature(self) -> None:
        grouped = self.deal("new", "$8-$13 Social Hour", "active")
        tier = self.deal("old", "$10 Social Hour Food and Drinks", "stale")

        self.assertEqual(crawl_deals.promotion_signature(grouped), "social hour")
        self.assertEqual(crawl_deals.promotion_signature(tier), "social hour")

    def test_replaced_stale_variants_leave_the_public_feed(self) -> None:
        now = datetime(2026, 9, 15, 12, tzinfo=timezone.utc)
        active = self.deal("new", "$8-$13 Social Hour", "active")
        stale = self.deal("old", "$10 Social Hour Food and Drinks", "stale")

        public, archived = crawl_deals.archive_replaced_variants([active, stale], now)

        self.assertEqual([item["id"] for item in public], ["new"])
        self.assertEqual(archived[0]["canonical_id"], "new")
        self.assertEqual(archived[0]["retired_reason"], "replaced_by_canonical_offer")

    def test_ambiguous_active_offers_do_not_retire_history(self) -> None:
        now = datetime(2026, 9, 15, 12, tzinfo=timezone.utc)
        first = self.deal("active-food", "$8 Happy Hour Food", "active")
        second = self.deal("active-drink", "$10 Happy Hour Drinks", "active")
        stale = self.deal("old", "$9 Happy Hour Special", "stale")

        public, archived = crawl_deals.archive_replaced_variants([first, second, stale], now)

        self.assertEqual({item["id"] for item in public}, {"active-food", "active-drink", "old"})
        self.assertEqual(archived, [])

    def test_only_newest_unmatched_stale_variant_stays_public(self) -> None:
        now = datetime(2026, 9, 15, 12, tzinfo=timezone.utc)
        older = self.deal("older", "Weekday Happy Hour", "stale")
        older["last_seen"] = "2026-09-10T12:00:00Z"
        newer = self.deal("newer", "Weekday Happy Hour Special", "stale")

        public, archived = crawl_deals.archive_replaced_variants([older, newer], now)

        self.assertEqual([item["id"] for item in public], ["newer"])
        self.assertEqual(archived[0]["canonical_id"], "newer")

    def test_verified_offer_rejects_merchandise_and_plain_package_prices(self) -> None:
        merchandise = self.deal("shirt", "All T-shirts $30 with free shipping", "active")
        merchandise.update({"candidate_text": merchandise["summary"], "tags": ["free", "dollar_amount"], "categories": ["general"]})
        package = self.deal("package", "Family Package 2 for $90 serving 5-6 people", "active")
        package.update({"candidate_text": package["summary"], "tags": ["dollar_amount"], "categories": ["food"]})
        special = self.deal("special", "Wednesday Fish and Chips Special for $17", "active")
        special.update({"candidate_text": special["summary"], "tags": ["dollar_amount", "weekday_special"], "categories": ["food"], "applies_days": ["wednesday"]})

        self.assertFalse(crawl_deals.is_verified_offer(merchandise))
        self.assertFalse(crawl_deals.is_verified_offer(package))
        self.assertTrue(crawl_deals.is_verified_offer(special))

    def test_verified_offer_keeps_named_recurring_special_from_specials_page(self) -> None:
        special = self.deal("prime-rib", "Prime Rib Friday", "active")
        special.update({
            "candidate_text": "Prime Rib Friday after 5 PM",
            "tags": ["weekday_special"],
            "categories": ["food"],
            "applies_days": ["friday"],
            "time_window": "After 5 PM",
            "source_notes": "Official daily weekday specials page",
        })

        self.assertTrue(crawl_deals.is_verified_offer(special))

    def test_semantic_duplicates_keep_the_richer_offer(self) -> None:
        brief = self.deal("brief", "Feast Special for $49", "active")
        brief.update({"candidate_text": brief["summary"], "details": [], "tags": ["dollar_amount", "deal_language"], "categories": ["food"]})
        rich = self.deal("rich", "Feast Special for $49 includes pizza, salad, wings, knots, and soda", "active", "https://example.com/deals")
        rich.update({"candidate_text": rich["summary"], "details": ["XL pizza and a 2-liter soda"], "tags": ["dollar_amount", "deal_language"], "categories": ["food"]})

        merged, suppressed = crawl_deals.merge_duplicate_deals([brief, rich])

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["id"], "rich")
        self.assertEqual(suppressed, {"brief"})
        self.assertEqual(len(merged[0]["source_urls"]), 2)

    def test_same_offer_name_with_different_hours_stays_separate(self) -> None:
        early = self.deal("early", "Happy Hour", "active")
        late = self.deal("late", "Happy Hour", "active")
        for deal, hours in ((early, "3pm-6pm"), (late, "9pm-11pm")):
            deal.update({"candidate_text": deal["summary"], "details": [], "tags": ["happy_hour"], "categories": ["food"], "time_window": hours})

        merged, suppressed = crawl_deals.merge_duplicate_deals([early, late])

        self.assertEqual(len(merged), 2)
        self.assertFalse(suppressed)

    def test_same_price_lunch_and_dinner_specials_stay_separate(self) -> None:
        lunch = self.deal("lunch", "Wednesday Lunch Special: Fish and Chips", "active")
        dinner = self.deal("dinner", "Wednesday Dinner Special: Fish and Chips", "active")
        for deal in (lunch, dinner):
            deal.update({"candidate_text": deal["summary"] + " for $17", "tags": ["dollar_amount"], "categories": ["food"]})

        merged, suppressed = crawl_deals.merge_duplicate_deals([lunch, dinner])

        self.assertEqual(len(merged), 2)
        self.assertFalse(suppressed)

    def test_differently_worded_same_bundle_merges(self) -> None:
        brief = self.deal("brief", "Feast Special for $49 includes pizza, salad, wings, knots, and soda", "active")
        rich = self.deal("rich", "Feast Special: XL 2-topping pizza, large salad, wings, knots, and 2-liter soda for $49", "active")
        for deal in (brief, rich):
            deal.update({"candidate_text": deal["summary"], "tags": ["dollar_amount", "deal_language"], "categories": ["food", "drink"]})

        merged, suppressed = crawl_deals.merge_duplicate_deals([brief, rich])

        self.assertEqual(len(merged), 1)
        self.assertEqual(len(suppressed), 1)


if __name__ == "__main__":
    unittest.main()
