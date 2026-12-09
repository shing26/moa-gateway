"""首屏 hero 的能力边界文案回归（B9-D）。

钉住四件事：
1. hero 标题不再承诺 Web 能完成仓库交付（不出现「能不能推 / 能不能合」）；
2. hero 写明交付 Run 的创建在命令行，并给出可照抄的命令；
3. hero-actions 同时提供对话、会话回看与审批队列入口；
4. hero 点名 DeliveryRun，说明边界指的是哪个概念。

断言按 hero 区域切片，避免把导航或后续区块的文案算进首屏。
"""

from __future__ import annotations

from app.rendering.dashboard_html import overview_page


def _hero() -> str:
    page = overview_page()
    start = page.index('<section class="hero"')
    end = page.index("</section>", start)
    return page[start:end]


def _hero_actions() -> str:
    hero = _hero()
    start = hero.index('<div class="hero-actions">')
    end = hero.index("</div>", start)
    return hero[start:end]


def test_hero_region_stops_promising_web_delivery():
    hero = _hero()
    start = hero.index('id="start-heading"')
    heading = hero[start : hero.index("</h2>", start)]
    # 标题改说 Web 能做的事，并把交付交给命令行
    assert "Web" in heading
    assert "命令行" in heading
    # 「能不能推 / 能不能合」在整个 hero 区都不许出现：写回 lede 或
    # hero-note 同样会让读者以为 Web 能完成交付，测试必须钉住整个区域。
    assert "能不能推" not in hero
    assert "能不能合" not in hero


def test_hero_names_the_cli_entrypoint_in_monospace():
    hero = _hero()
    assert "python -m app.cli delivery run" in hero
    # 命令以等宽 code 呈现，可直接照抄
    assert '<code class="mono">python -m app.cli delivery run</code>' in hero


def test_hero_actions_offer_chat_sessions_and_approvals():
    actions = _hero_actions()
    assert 'href="/dashboard/chat"' in actions
    assert 'href="/dashboard/sessions"' in actions
    assert 'href="/dashboard/product/approvals"' in actions
    assert "开始一个任务" in actions
    assert "回看任务记录" in actions
    # W-P1 §3.2：审批队列扩为审批中心，导航与 hero 入口同名
    assert "审批中心" in actions


def test_hero_names_delivery_run_concept():
    assert "DeliveryRun" in _hero()


def test_hero_lede_places_run_creation_on_the_command_line():
    hero = _hero()
    lede = hero[hero.index('class="hero-lede"') :]
    assert "创建仓库交付 Run" in lede
    assert "命令行" in lede
    assert "推送" in lede
    assert "合并" in lede
