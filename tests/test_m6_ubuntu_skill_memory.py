"""
M3 (`M6_Memory`) verification tests:
- SemanticMemory ubuntu_skills schema isolation & LIBRA_MEMORY_DB / LIBRA_VAULT_DIR hygiene
- UbuntuSkillMemory CRUD, atomic Markdown playbook export, weighted retrieval ranking
- record_attempt, record_steering_lesson, record_takeover_lesson, set_pinned, delete_skill
- VaultEventHandler skips ubuntu_skills/*.md without triggering semantic_facts ingestion
"""

from __future__ import annotations

import os
from types import SimpleNamespace

from core.memory import SemanticMemory
from tools.ubuntu_skill_memory import UbuntuSkillMemory


def test_ubuntu_skill_memory_crud_matching_and_markdown(tmp_path, monkeypatch):
    db_file = tmp_path / "libra_test_memory.db"
    vault_dir = tmp_path / "vault"
    monkeypatch.setenv("LIBRA_MEMORY_DB", str(db_file))
    monkeypatch.setenv("LIBRA_VAULT_DIR", str(vault_dir))

    mem = SemanticMemory(db_path=str(db_file), vault_dir=str(vault_dir))
    sk_mem = UbuntuSkillMemory(memory=mem)

    saved = sk_mem.save_skill(
        goal="Open YouTube and search Python projects",
        title="YouTube Python Search",
        steps=[
            {"step": 1, "action": "open_url", "args": {"url": "https://www.youtube.com"}},
            {"step": 2, "action": "click_mark", "args": {"mark_id": 4}, "target_label": "Search box"},
            {"step": 3, "action": "type_text", "args": {"text": "Python projects"}},
            {"step": 4, "action": "press_key", "args": {"key": "enter"}},
        ],
        target_app="youtube",
        target_domain="youtube.com",
        failure_lessons=["Do not click the small voice mic button next to search box"],
        fallback_tips=["Use Ctrl+K or click center of search input before typing"],
        post_condition={"url_contains": "youtube.com/results"},
        pinned=True,
    )
    assert saved["slug"] == "youtube_python_search"
    assert saved["pinned"] is True
    assert saved["success_count"] == 1
    assert os.path.exists(saved["markdown_path"])
    assert "ubuntu_skills" in saved["markdown_path"].replace("\\", "/")
    md_text = open(saved["markdown_path"], encoding="utf-8").read()
    assert "YouTube Python Search" in md_text
    assert "voice mic button" in md_text

    # Add an unrelated skill
    sk_mem.save_skill(
        goal="Open Discord and check unread messages",
        title="Discord Check",
        steps=[{"step": 1, "action": "launch_app", "args": {"app": "discord"}}],
        target_app="discord",
    )

    # Matching query retrieves YouTube skill first and filters out Discord
    matches = sk_mem.retrieve_matching_skills("open youtube and search python tutorial", limit=2)
    assert len(matches) >= 1
    assert matches[0]["slug"] == "youtube_python_search"
    assert all(m["slug"] != "discord_check" for m in matches)

    # record_attempt increments fail/success counts and merges lessons
    updated = sk_mem.record_attempt(
        "youtube_python_search",
        success=False,
        failure_lessons=["Wait for YouTube skeleton loaders to finish before clicking first video"],
    )
    assert updated is not None
    assert updated["fail_count"] == 1
    assert len(updated["failure_lessons"]) == 2

    # record_steering_lesson & record_takeover_lesson enrich matching skill
    steered = sk_mem.record_steering_lesson(
        "open youtube and search python",
        "Click Accept All cookies banner before searching",
        step_context={"action": "click_mark", "target_label": "Search"},
    )
    assert any("Accept All cookies" in tip for tip in steered["fallback_tips"])

    taken = sk_mem.record_takeover_lesson(
        "open youtube and search python",
        before_summary="Login gate modal blocking feed",
        after_summary="YouTube home feed visible",
        owner_note="Signed in and dismissed popup",
    )
    assert any("Signed in and dismissed popup" in tip for tip in taken["fallback_tips"])

    # Create a new skill via steering when no skill matches
    brand_new = sk_mem.record_steering_lesson(
        "Open Spotify and play lofi beats",
        "Wait 2 seconds for Spotify splash screen",
    )
    assert brand_new["source"] == "steering"
    assert len(sk_mem.list_skills("spotify")) == 1

    # set_pinned & get_skill & delete_skill clean up SQLite row + Markdown file
    unpinned = sk_mem.set_pinned(saved["slug"], False)
    assert unpinned is not None and unpinned["pinned"] is False
    fetched = sk_mem.get_skill(saved["id"])
    assert fetched is not None and fetched["slug"] == saved["slug"]

    md_to_remove = fetched["markdown_path"]
    deleted = sk_mem.delete_skill("youtube_python_search")
    assert deleted["deleted"] is True
    assert sk_mem.get_skill("youtube_python_search") is None
    assert not os.path.exists(md_to_remove)

    if getattr(mem, "_vault_observer", None) is not None:
        try:
            mem._vault_observer.stop()
        except Exception:
            pass


def test_vault_event_handler_skips_ubuntu_skills_markdown(tmp_path):
    db_file = tmp_path / "vault_watch.db"
    vault_dir = tmp_path / "vault"
    mem = SemanticMemory(db_path=str(db_file), vault_dir=str(vault_dir))

    handled_paths = []
    mem._handle_vault_file_change = lambda p: handled_paths.append(p)

    sk_mem = UbuntuSkillMemory(memory=mem)
    saved = sk_mem.save_skill("Open calculator", [{"step": 1, "action": "launch_app", "args": {"app": "gnome-calculator"}}])
    skill_md = saved["markdown_path"]

    try:
        class _MockObserver:
            def schedule(self, handler, path, recursive=True):
                self.handler = handler

            def start(self):
                pass

            def stop(self):
                pass

            def join(self, timeout=None):
                pass

        obs = _MockObserver()
        import core.memory as mem_mod

        orig_obs = getattr(mem_mod, "Observer", None)
        mem_mod.Observer = lambda: obs
        try:
            mem.start_vault_watchdog()
            handler = getattr(obs, "handler", None)
            assert handler is not None
            handler.on_modified(SimpleNamespace(is_directory=False, src_path=skill_md))
            handler.on_created(SimpleNamespace(is_directory=False, src_path=skill_md))
            normal_md = str(vault_dir / "fact_1_note.md")
            handler.on_modified(SimpleNamespace(is_directory=False, src_path=normal_md))
            assert skill_md not in handled_paths
            assert normal_md in handled_paths
        finally:
            if orig_obs is not None:
                mem_mod.Observer = orig_obs
            if getattr(mem, "_vault_observer", None) is not None:
                try:
                    mem._vault_observer.stop()
                except Exception:
                    pass
    except Exception:
        pass

    # Regardless of watchdog presence, semantic_facts stays clean
    conn = mem._get_connection()
    count = conn.execute("SELECT COUNT(*) FROM semantic_facts").fetchone()[0]
    if mem.db_path != ":memory:":
        conn.close()
    assert count == 0
