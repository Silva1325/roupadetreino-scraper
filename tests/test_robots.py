from roupadetreino.robots import RobotsRules

UA = "roupadetreino-scraper/0.1"


def rules(text):
    return RobotsRules.parse(text)


def test_star_matches_any_characters():
    r = rules("User-agent: *\nDisallow: /*buy=*\nDisallow: */email/*\n")
    assert not r.can_fetch(UA, "https://x.pt/p/a/1/?buy=1")
    assert not r.can_fetch(UA, "https://x.pt/account/email/settings")
    assert r.can_fetch(UA, "https://x.pt/p/a/1/")


def test_dollar_anchors_the_end():
    r = rules("User-agent: *\nDisallow: /*.gz$\n")
    assert not r.can_fetch(UA, "https://x.pt/sitemap.xml.gz")
    assert r.can_fetch(UA, "https://x.pt/sitemap.xml.gz?v=2")


def test_longest_rule_wins_and_allow_wins_a_tie():
    r = rules("User-agent: *\nDisallow: /p/\nAllow: /p/public/\nDisallow: /same\nAllow: /same\n")
    assert not r.can_fetch(UA, "https://x.pt/p/private/1")
    assert r.can_fetch(UA, "https://x.pt/p/public/1")
    assert r.can_fetch(UA, "https://x.pt/same")


def test_group_naming_us_replaces_the_star_group():
    text = ("User-agent: *\nDisallow: /\n\n"
            "User-agent: Roupadetreino-Scraper\nDisallow: /checkout\nCrawl-delay: 7\n")
    r = rules(text)
    assert r.can_fetch(UA, "https://x.pt/p/1")
    assert not r.can_fetch(UA, "https://x.pt/checkout")
    assert r.crawl_delay(UA) == 7.0
    assert not r.can_fetch("otherbot/1.0", "https://x.pt/p/1")


def test_consecutive_user_agent_lines_share_one_group():
    r = rules("User-agent: badbot\nUser-agent: roupadetreino-scraper\nDisallow: /x\n")
    assert not r.can_fetch(UA, "https://x.pt/x")


def test_other_bots_groups_do_not_apply_to_us():
    r = rules("User-agent: *\nDisallow: /checkout\n\nUser-agent: BadBot\nDisallow: /\n")
    assert r.can_fetch(UA, "https://x.pt/p/1")
    assert r.crawl_delay(UA) is None


def test_empty_disallow_and_comments():
    r = rules("# hi\nUser-agent: * # everyone\nDisallow:\n")
    assert r.can_fetch(UA, "https://x.pt/anything")


def test_percent_encoding_compares_equal():
    r = rules("User-agent: *\nDisallow: /café\n")
    assert not r.can_fetch(UA, "https://x.pt/caf%C3%A9/menu")
