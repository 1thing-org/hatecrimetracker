import main


def test_share_preview_renders_og_meta_and_redirect_for_news(monkeypatch):
    monkeypatch.setattr(
        main,
        "get_incident_by_id",
        lambda _id: (
            {
                "id": "news-42",
                "type": "news",
                "title": 'Headline with "Quotes" & <Tags>',
                "abstract": "Detailed summary of the incident.",
                "incident_location": "CA",
                "attachments": ["https://cdn.example.com/clip.mp4", "https://cdn.example.com/photo.jpg"],
            },
            200,
        ),
    )
    monkeypatch.setattr(main, "translate_incidents", lambda items, _lang: items)
    monkeypatch.setattr(main, "clean_unused_translation", lambda items, _lang: items)

    client = main.app.test_client()
    resp = client.get("/share/news-42")
    body = resp.get_data(as_text=True)

    assert resp.status_code == 200
    assert "text/html" in resp.headers["Content-Type"]
    assert "public, max-age=300" in resp.headers["Cache-Control"]
    assert 'property="og:title" content="Headline with &quot;Quotes&quot; &amp; &lt;Tags&gt; - Anti-Asian Hate Crime Tracker"' in body
    assert 'property="og:description" content="Detailed summary of the incident."' in body
    assert 'property="og:url" content="https://hatecrimetracker.1thing.org/incidents/news-42"' in body
    # Skips .mp4 video and picks the first image attachment
    assert 'property="og:image" content="https://cdn.example.com/photo.jpg"' in body
    assert 'name="twitter:card" content="summary_large_image"' in body
    assert 'content="0;url=https://hatecrimetracker.1thing.org/incidents/news-42"' in body


def test_share_preview_falls_back_to_default_image_and_preserves_lang(monkeypatch):
    monkeypatch.setattr(
        main,
        "get_incident_by_id",
        lambda _id: (
            {
                "id": "sr-9",
                "type": "self_report",
                "self_report_status": "approved",
                "abstract": "Approved community report.",
                "attachments": [],
            },
            200,
        ),
    )
    monkeypatch.setattr(main, "translate_incidents", lambda items, _lang: items)
    monkeypatch.setattr(main, "clean_unused_translation", lambda items, _lang: items)

    client = main.app.test_client()
    resp = client.get("/share/sr-9?lang=zh_CN")
    body = resp.get_data(as_text=True)

    assert resp.status_code == 200
    assert 'property="og:title" content="User Reported Incident - Anti-Asian Hate Crime Tracker"' in body
    assert f'property="og:image" content="{main.DEFAULT_SHARE_IMAGE}"' in body
    assert "https://hatecrimetracker.1thing.org/incidents/sr-9?lang=zh_CN" in body


def test_share_preview_hides_unapproved_self_report(monkeypatch):
    monkeypatch.setattr(
        main,
        "get_incident_by_id",
        lambda _id: (
            {
                "id": "sr-pending",
                "type": "self_report",
                "self_report_status": "new",
                "abstract": "Private unreviewed report.",
            },
            200,
        ),
    )

    client = main.app.test_client()
    resp = client.get("/share/sr-pending")

    assert resp.status_code == 404
    assert "Private unreviewed report" not in resp.get_data(as_text=True)


def test_share_preview_returns_404_when_missing(monkeypatch):
    monkeypatch.setattr(
        main,
        "get_incident_by_id",
        lambda _id: ({"error": "Report ID not found"}, 404),
    )

    client = main.app.test_client()
    resp = client.get("/share/does-not-exist")

    assert resp.status_code == 404
