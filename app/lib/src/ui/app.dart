// Application shell: top navigation (hash routed pages), theme, alerts bell, connection status,
// WebSocket event handling (agent ↔ active chart view sync, drawings, alerts, navigation).
import 'dart:async';
import 'dart:convert';
import 'dart:js_interop';
import 'dart:js_interop_unsafe';

import 'package:web/web.dart';

import '../chart/chart_page.dart';
import '../chart/chart_panel.dart';
import '../core/json.dart';
import '../core/layers.dart';
import '../core/models.dart';
import 'api.dart';
import 'dom.dart';
import 'events.dart';
import 'financier_mode.dart';
import 'inbox.dart';
import 'kit/icons.dart';
import 'kit/overlay.dart';
import 'kit/state.dart';
import 'pages/calendar.dart';
import 'pages/claude.dart';
import 'quick_chat.dart';
import 'pages/heatmap.dart';
import 'pages/journal.dart';
import 'pages/portfolio.dart';
import 'pages/qbench/arb.dart';
import 'pages/qbench/common.dart';
import 'pages/qbench/library.dart';
import 'pages/qbench/quant_lab.dart';
import 'pages/qbench/signals.dart';
import 'pages/markets.dart';
import 'pages/screener.dart';
import 'pages/trading.dart';
import 'panels/dock.dart';
import 'store.dart';
import 'trading_state.dart';
import 'trading_ui.dart';
import '../core/trading.dart';

const pages = [
  ('chart', 'Chart', 'candles'),
  ('screener', 'Screener', 'filter'),
  ('heatmap', 'Heatmap', 'map'),
  ('markets', 'Markets', 'globe'),
  ('calendar', 'Calendar', 'calendar'),
  ('trading', 'Trading', 'wallet'),
  ('journal', 'Journal', 'note'),
  ('portfolio', 'Portfolio', 'pie'),
  ('claude', 'Claude', 'bot'),
];

class App {
  final HTMLElement mount;
  final HTMLElement _nav = h('header.app-nav');
  final HTMLElement _pages = h('main.app-pages');
  late final Dock dock;
  late final ChartPage chartPage;
  late final QuickChat quickChat;
  final Map<String, HTMLElement> _pageRoots = {};
  final Map<String, Object> _pageObjects = {};
  final Scope _scope = Scope();
  int _activitySeq = 0;
  bool _applyingRemoteView = false;
  bool _firstHello = true;
  final Set<String> _toastedEvents = {}; // inbox entries already shown as a toast in this tab
  final _viewSync = Debouncer(400);
  bool _qbench = false; // last seen 'Show QBench Controls'
  bool _financier = false; // last seen Mode == Financier
  late final FinancierFrame _fin;
  bool get _finCreated => _pageRoots.containsKey('chart'); // _fin is created with the chart page

  App(this.mount);

  Future<void> start() async {
    installTooltips();
    await store.restore();
    _applyTheme();
    final fromHash = _pageFromHash();
    if (fromHash != null) store.page.value = fromHash;

    dock = Dock(onCreateAlert: (s) => showAlertDialog(s));
    chartPage = ChartPage(dock.root);
    _pageRoots['chart'] = chartPage.root;
    _pageObjects['chart'] = chartPage;
    _fin = FinancierFrame(onOpenSymbol: (sym) {
      store.activeChart.symbol.value = sym;
      store.page.value = 'chart';
      setMode('autobench');
    }, onOpenPage: (page, tab) {
      if (!pages.any((p) => p.$1 == page)) return;
      if (tab != null) store.setPref('$page.tab', tab);
      store.page.value = page;
      setMode('autobench');
      final po = _pageObjects[page];
      if (tab != null && po is TradingPage) po.selectTab(tab);
      if (tab != null && po is PortfolioPage) po.selectTab(tab);
    });
    if (fromHash != null) store.setPref('mode', 'autobench'); // #chart etc. open Autobench
    _modeFromHash();
    _financier = financierMode;
    replace(mount, h('div.app', [_nav, _pages]));
    _scope.listen(store.page, (_) => _showPage(), now: true);
    _scope.listen(store.theme, (_) => _applyTheme());
    _scope.listen(store.status, (_) => _renderNav());
    _scope.listen(store.provider, (_) => _renderNav());
    _scope.listen(store.alerts, (_) => _renderNav());
    _scope.listen(store.inboxUnread, (_) => _renderNav());
    _scope.listen(trade.status, (_) => _renderNav());
    _scope.listen(trade.pending, (_) => _renderNav());
    _qbench = qbenchOn;
    _scope.listen(store.prefs, (_) {
      if (financierMode != _financier) {
        _financier = financierMode;
        _showPage();
      }
      if (qbenchOn == _qbench) return;
      _qbench = qbenchOn;
      if (!_qbench && isQbenchPage(store.page.value)) store.page.value = 'chart';
      _renderNav();
    });
    trade.start();
    window.addEventListener('hashchange', ((Event _) {
      final p = _pageFromHash();
      if (p != null) {
        store.page.value = p;
        if (financierMode) setMode('autobench');
      }
      _modeFromHash();
    }).toJS);
    window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', ((Event _) => _applyTheme()).toJS);
    window.addEventListener('create-alert', ((CustomEvent e) {
      showAlertDialog((e.detail as JSString).toDart);
    }).toJS);

    // agent sync: what the user looks at on the active chart is the shared "view"
    void watchActive() {
      for (final c in store.charts) {
        for (final o in <Obs<Object?>>[c.symbol, c.interval]) {
          _scope.add(o.listen((_) {
            if (identical(c, store.activeChart)) _pushView();
          }));
        }
      }
    }

    _scope.listen(store.configVersion, (_) {
      if (store.lastConfigChanged == store.activeChart.symbol.value) _pushView();
    });
    // save everything still pending when the tab is hidden or closed
    document.addEventListener('visibilitychange', ((Event _) {
      if (document.hidden) store.flush();
    }).toJS);
    window.addEventListener('pagehide', ((Event _) => store.flush()).toJS);

    watchActive();
    _scope.listen(store.layoutVersion, (_) => watchActive());
    _scope.listen(store.active, (_) => _pushView());

    attempt(api.indicatorList()).then((s) {
      if (s != null) store.specs.value = s;
    });
    api.health().then((hj) {
      store.provider.value = '${hj['bar_provider'].s ?? '?'}${hj['feed'].s != null ? '/${hj['feed'].s}' : ''}';
    }, onError: (Object _) => store.provider.value = 'offline');
    store.loadAlerts();
    quickChat = QuickChat(_viewContext);
    // ⌘K / Ctrl+K: quick chat with Claude from any page (also while typing in a field)
    document.addEventListener('keydown', ((KeyboardEvent e) {
      if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() == 'k') {
        e.preventDefault();
        e.stopPropagation();
        quickChat.toggle();
      }
    }).toJS, true.toJS);
    EventStream(onEvent: _onEvent, onStatus: (s) => store.status.value = s);
    _renderNav();
  }

  /// What the user has open, sent with quick-chat messages so Claude knows what "this" refers to.
  Map<String, Object?> _viewContext() {
    if (financierMode) return {..._fin.agentContext(), 'page': 'financier'};
    final page = store.page.value;
    String p(String key) => store.pref<Object?>(key)?.toString() ?? '';
    final detail = switch (_pageObjects[page]) {
      ChartPage c => c.agentContext(),
      ScreenerPage s => s.agentContext(),
      PortfolioPage pf => pf.agentContext(),
      QuantLabPage q => q.agentContext(),
      QSignalsPage q => q.agentContext(),
      QArbPage q => q.agentContext(),
      QLibPage q => q.agentContext(),
      _ => switch (page) {
          'heatmap' => {...store.heatmapState.value},
          'trading' => {'account': ?trade.status.value?.account, 'tab': p('trading.tab')},
          'journal' => {'tab': p('journal.tab'), 'days': store.pref<Object?>('journal.days')},
          'calendar' => {'tab': p('calendar.tab'), 'universe': p('calendar.universe')},
          'markets' => {'sector_period': p('markets.sectorPeriod'), 'board': p('markets.boardGroup')},
          _ => <String, Object?>{},
        },
    };
    return {...detail, 'page': page};
  }

  /// `#financier` or `#financier/<page>` switches to Financier mode.
  void _modeFromHash() {
    final parts = window.location.hash.replaceFirst('#', '').split('/');
    if (parts.first != 'financier') return;
    final dest = parts.length > 1 && financierPages.any((p) => p.$1 == parts[1]) ? parts[1] : null;
    if (dest != null) store.setPref('financier.destination', dest);
    setMode('financier');
    if (dest != null && financierMode) _fin.navigate(dest);
  }

  String? _pageFromHash() {
    final hash = window.location.hash.replaceFirst('#', '').split('/').first;
    if (isQbenchPage(hash)) return qbenchOn ? hash : null;
    return pages.any((p) => p.$1 == hash) ? hash : null;
  }

  void _toggleQbench() {
    store.setPref('qbench.on', !qbenchOn);
    toast(qbenchOn ? 'Quant Lab, Q-Signals, Arb & Hedge and Strategies are in the top bar; the chart gets a Quant panel and '
            'the screener QBench factor fields.' : 'QBench pages and controls are hidden.',
        title: qbenchOn ? 'QBench controls shown' : 'QBench controls hidden', ms: 5000);
  }

  HTMLElement _qbenchBtn() => h('button.nav-btn${qbenchOn ? '.qb-on' : ''}', icon('sigma', size: 17), {
        'type': 'button',
        'data-tip': 'QBench: quant workstation',
        'aria-label': 'QBench',
      }, {
        'click': (e) => showMenu([
              MenuItem('Show QBench Controls', checked: qbenchOn, onSelect: _toggleQbench,
                  hint: 'Quant pages, the chart Quant panel and factor fields in the screener'),
              if (qbenchOn) ...[
                const MenuItem.divider(),
                for (final (key, label, ic) in qbenchPages)
                  MenuItem(label, iconName: ic, onSelect: () => store.page.value = key),
              ],
            ], anchor: e.currentTarget as Element, align: 'end'),
      });

  // ---------------------------------------------------------------- navigation

  /// The Mode selector: Autobench (this workbench) or Financier (the finance console).
  HTMLElement _modeSelect() {
    final fin = financierMode;
    return h('button.mode-btn${fin ? '.fin' : ''}', [
      h('img', null, {'src': 'favicon.svg', 'alt': '', 'width': '20', 'height': '20'}),
      h('span.mode-label', [h('span.mode-k', 'Mode'), h('b', fin ? 'Financier' : 'Autobench')]),
      icon('chev-down', size: 14),
    ], {
      'type': 'button',
      'aria-label': 'Mode: ${fin ? 'Financier' : 'Autobench'}',
      'aria-haspopup': 'menu',
      'data-tip': 'Mode',
      'data-tip-pos': 'bottom',
    }, {
      'click': (e) => showMenu([
            MenuItem('Autobench', iconName: 'candles', checked: !fin, onSelect: () => setMode('autobench'),
                hint: 'Charts, research, trading'),
            MenuItem('Financier', iconName: 'wallet', checked: fin, onSelect: () => setMode('financier'),
                hint: 'Accounts, budgets, forecasts'),
            if (fin) ...[
              const MenuItem.divider(),
              for (final (k, label) in financierPages)
                MenuItem(label, checked: _fin.destination == k, onSelect: () => _fin.navigate(k)),
            ],
          ], anchor: e.currentTarget as Element),
    });
  }

  void _renderNav() {
    final current = store.page.value;
    final triggered = store.alerts.value.where((a) => a.status == 'triggered').length;
    final active = store.alerts.value.where((a) => a.status == 'active').length;
    final unread = store.inboxUnread.value;
    final st = store.status.value;
    // with QBench on there are 13 tabs: inactive ones collapse to icons (+ tooltip) on narrower screens (CSS)
    _nav.classList.toggle('qb', qbenchOn && !financierMode);
    _nav.classList.toggle('fin', financierMode);
    if (financierMode) {
      replace(_nav, [
        _modeSelect(),
        h('span.spacer'),
        h('button.nav-btn', icon('bot', size: 17), {
          'type': 'button',
          'data-tip': 'Ask Claude about what is on screen (⌘K)',
          'aria-label': 'Quick chat with Claude',
        }, {
          'click': (_) => quickChat.toggle(),
        }),
        h('button.nav-btn.inbox-btn', [icon('inbox', size: 17), if (unread > 0) h('span.nav-badge', unread > 99 ? '99+' : '$unread')], {
          'type': 'button',
          'data-tip': unread > 0 ? '$unread unread alert${unread == 1 ? '' : 's'}' : 'Inbox: alerts that fired',
          'aria-label': 'Inbox',
        }, {
          'click': (e) => toggleInbox(e.currentTarget as Element),
        }),
        _themeBtn(),
      ]);
      return;
    }
    replace(_nav, [
      _modeSelect(),
      h('nav.page-tabs', [
        for (final (key, label, ic) in pages)
          h('a.page-tab${key == current ? '.on' : ''}', [icon(ic, size: 16), h('span', label)], {
            'href': '#$key',
            'aria-current': key == current ? 'page' : 'false',
            if (qbenchOn) 'data-tip': label,
            if (qbenchOn) 'data-tip-pos': 'bottom',
          }),
        if (qbenchOn) ...[
          h('span.qb-nav-sep', 'QBench', {'aria-hidden': 'true'}),
          for (final (key, label, ic) in qbenchPages)
            h('a.page-tab.qb-tab${key == current ? '.on' : ''}', [icon(ic, size: 16), h('span', label)],
                {'href': '#$key', 'aria-current': key == current ? 'page' : 'false', 'data-tip': label, 'data-tip-pos': 'bottom',
                  'aria-label': label}),
        ],
      ]),
      h('span.spacer'),
      _tradeNav(),
      _qbenchBtn(),
      h('button.nav-btn', icon('bot', size: 17), {
        'type': 'button',
        'data-tip': 'Ask Claude about what is on screen (⌘K)',
        'aria-label': 'Quick chat with Claude',
      }, {
        'click': (_) => quickChat.toggle(),
      }),
      h('button.nav-btn.inbox-btn', [icon('inbox', size: 17), if (unread > 0) h('span.nav-badge', unread > 99 ? '99+' : '$unread')], {
        'type': 'button',
        'data-tip': unread > 0 ? '$unread unread alert${unread == 1 ? '' : 's'}' : 'Inbox: alerts that fired',
        'aria-label': 'Inbox',
      }, {
        'click': (e) => toggleInbox(e.currentTarget as Element),
      }),
      h('button.nav-btn', icon('alarm', size: 17), {
        'type': 'button',
        'data-tip': '$active active alert${active == 1 ? '' : 's'}${triggered > 0 ? ', $triggered triggered' : ''}',
        'aria-label': 'Alerts',
      }, {
        'click': (_) {
          store.page.value = 'chart';
          store.panel.value = 'alerts';
        },
      }),
      _themeBtn(),
      h('button.nav-btn', icon('keyboard', size: 17),
          {'type': 'button', 'data-tip': 'Keyboard shortcuts (?)', 'aria-label': 'Shortcuts'}, {'click': (_) => showShortcuts()}),
      h('div.conn', [
        h(st == 'open' ? 'span.dot.ok' : 'span.dot.warn'),
        h('span.muted.small', '${st == 'open' ? 'live' : st} · ${store.provider.value}'),
      ], {'data-tip': 'Live connection to the backend; agent updates arrive here', 'data-tip-pos': 'bottom'}),
    ]);
  }

  HTMLElement _tradeNav() {
    final st = trade.status.value;
    final pending = trade.pending.value.length;
    if (st == null) return h('span');
    final label = !st.connected ? '${st.brokerLabel} offline' : '${st.brokerLabel} ${st.isLive ? 'LIVE' : 'PAPER'}';
    return h('button.nav-btn.trade-nav${st.halted ? '.halted' : ''}${st.isLive ? '.live' : ''}', [
      h('span.dot${st.connected ? '.ok' : '.warn'}'),
      h('span.small', st.halted ? 'HALTED' : label),
      if (pending > 0) h('span.nav-badge.agent', '$pending'),
    ], {
      'type': 'button',
      'data-tip': pending > 0
          ? '$pending agent order proposal${pending == 1 ? '' : 's'} awaiting your approval'
          : (st.connected ? 'Account ${st.account ?? ''} · agent orders: ${st.mode == 'auto' ? 'auto (paper)' : 'you confirm each'}' : (st.message ?? '')),
      'data-tip-pos': 'bottom',
      'aria-label': 'Trading account',
    }, {
      'click': (_) {
        if (pending > 0) store.setPref('trading.tab', 'proposals');
        store.page.value = 'trading';
      },
    });
  }

  HTMLElement _themeBtn() =>
      h('button.nav-btn', icon(_themeIcon, size: 17), {'type': 'button', 'data-tip': 'Theme: ${store.theme.value}', 'aria-label': 'Theme'}, {
        'click': (e) => showMenu([
              for (final (k, label) in [('system', 'System'), ('dark', 'Dark'), ('light', 'Light')])
                MenuItem(label, checked: store.theme.value == k, onSelect: () {
                  store.theme.value = k;
                  store.save();
                }),
            ], anchor: e.currentTarget as Element, align: 'end'),
      });

  String get _themeIcon => store.theme.value == 'light' ? 'sun' : store.theme.value == 'dark' ? 'moon' : 'settings';

  bool get _dark => document.documentElement!.getAttribute('data-theme') != 'light';

  void _showPage() {
    document.body!.classList.toggle('fin-mode', financierMode);
    if (financierMode) {
      if (!window.location.hash.startsWith('#financier')) window.history.replaceState(null, '', '#financier');
      if (!_pages.contains(_fin.root)) _pages.append(_fin.root);
      for (final e in _pageRoots.values) {
        e.isHidden = true;
      }
      _fin.root.isHidden = false;
      _fin.onShow(dark: _dark);
      _renderNav();
      store.save();
      return;
    }
    _fin.root.isHidden = true;
    final key = store.page.value;
    if (isQbenchPage(key) && !qbenchOn) {
      store.page.value = 'chart';
      return;
    }
    if (_pageFromHash() != key) window.history.replaceState(null, '', '#$key');
    _pageRoots.putIfAbsent(key, () => _createPage(key));
    for (final e in _pageRoots.entries) {
      if (!_pages.contains(e.value)) _pages.append(e.value);
      e.value.isHidden = e.key != key;
    }
    switch (_pageObjects[key]) {
      case ScreenerPage p:
        p.onShow();
      case HeatmapPage p:
        p.onShow();
      case MarketsPage p:
        p.onShow();
      case CalendarPage p:
        p.onShow();
      case TradingPage p:
        p.onShow();
      case JournalPage p:
        p.onShow();
      case PortfolioPage p:
        p.onShow();
      case ClaudePage p:
        p.onShow();
      case QuantLabPage p:
        p.onShow();
      case QSignalsPage p:
        p.onShow();
      case QArbPage p:
        p.onShow();
      case QLibPage p:
        p.onShow();
      case ChartPage p:
        for (final panel in p.panels) {
          panel.engine.invalidate();
        }
    }
    _renderNav();
    store.save();
  }

  HTMLElement _createPage(String key) {
    switch (key) {
      case 'screener':
        final p = ScreenerPage();
        _pageObjects[key] = p;
        return p.root;
      case 'heatmap':
        final p = HeatmapPage();
        _pageObjects[key] = p;
        return p.root;
      case 'markets':
        final p = MarketsPage();
        _pageObjects[key] = p;
        return p.root;
      case 'calendar':
        final p = CalendarPage();
        _pageObjects[key] = p;
        return p.root;
      case 'trading':
        final p = TradingPage();
        _pageObjects[key] = p;
        return p.root;
      case 'journal':
        final p = JournalPage();
        _pageObjects[key] = p;
        return p.root;
      case 'portfolio':
        final p = PortfolioPage();
        _pageObjects[key] = p;
        return p.root;
      case 'claude':
        final p = ClaudePage();
        _pageObjects[key] = p;
        return p.root;
      case 'qlab':
        final p = QuantLabPage();
        _pageObjects[key] = p;
        return p.root;
      case 'qsignals':
        final p = QSignalsPage();
        _pageObjects[key] = p;
        return p.root;
      case 'qarb':
        final p = QArbPage();
        _pageObjects[key] = p;
        return p.root;
      case 'qlib':
        final p = QLibPage();
        _pageObjects[key] = p;
        return p.root;
      default:
        return chartPage.root;
    }
  }

  void _applyTheme() {
    final t = store.theme.value;
    final prefersLight = window.matchMedia('(prefers-color-scheme: light)').matches;
    final dark = t == 'dark' || (t == 'system' && !prefersLight);
    document.documentElement!.setAttribute('data-theme', dark ? 'dark' : 'light');
    if (_finCreated) _fin.setTheme(dark);
    // canvases read their colors from CSS variables
    Timer.run(() {
      for (final p in chartPage.panels) {
        p.engine.refreshTheme();
      }
      final hm = _pageObjects['heatmap'];
      if (hm is HeatmapPage) hm.redraw();
    });
    if (_nav.isConnected) _renderNav();
  }

  // ---------------------------------------------------------------- agent view sync

  void _pushView() {
    if (_applyingRemoteView) return;
    _viewSync(() {
      final c = store.activeChart;
      final cfg = store.configNow(c.symbol.value);
      request('/api/view', method: 'PUT', body: {
        'symbol': c.symbol.value,
        'interval': c.interval.value,
        // what is on screen: the indicators of the visible layers that apply at this interval
        'indicators': [
          if (cfg != null)
            for (final i in cfg.shownAt(c.interval.value))
              if (i.kind == ItemKind.indicator) i.ref.toJson(),
        ],
      }).catchError((Object _) => const J(null));
    });
  }

  void _applyRemoteView(J v) {
    final c = store.activeChart;
    _applyingRemoteView = true;
    try {
      if (v['symbol'].s != null) c.symbol.value = v['symbol'].s!;
      if (v['interval'].s != null) c.interval.value = v['interval'].s!;
    } finally {
      _applyingRemoteView = false;
    }
    if (v['indicators'].v is List) {
      // the agent's indicators live in the symbol's Agent layer, next to (not instead of) the user's
      final refs = [for (final r in v['indicators'].list) IndicatorRef.fromJson(r)];
      final sym = c.symbol.value;
      store.config(sym).then((cfg) {
        final mine = {for (final l in cfg.layers) if (l.id != agentLayerId) for (final i in l.items) if (i.kind == ItemKind.indicator) jsonEncode(i.ref.toJson())};
        store.editConfig(sym, (cc) {
          final agent = cc.agentLayer()..visible = true;
          agent.items.removeWhere((i) => i.kind == ItemKind.indicator);
          for (final r in refs) {
            if (mine.contains(jsonEncode(r.toJson()))) continue; // already on the user's layers
            agent.items.add(LayerItem.indicator(newId('a'), r.name, Map.of(r.params)));
          }
        }, label: 'Agent indicators');
      });
    }
    final from = v['from_time'].i;
    if (from != null) {
      // once bars for the (possibly new) symbol have loaded
      Timer(const Duration(milliseconds: 1200), () => chartPage.activePanel?.setVisibleTimes(from, v['to_time'].i));
    }
  }

  // ---------------------------------------------------------------- events

  void _pushActivity(String text, String kind, String? sym) {
    final now = DateTime.now();
    final list = store.activity.value;
    final last = list.isEmpty ? null : list.first;
    if (last != null && last.kind == kind && last.symbol == sym && now.difference(last.at).inSeconds < 3 &&
        last.text.startsWith('Drew') && text.startsWith('Drew')) {
      final m = RegExp(r'Drew (\d+) objects?').firstMatch(last.text);
      final count = (m == null ? 1 : int.parse(m.group(1)!)) + 1;
      store.activity.value = [Activity(last.id, now, 'Drew $count objects on $sym', sym, kind), ...list.skip(1)];
    } else {
      store.activity.value = [Activity(++_activitySeq, now, text, sym, kind), ...list.take(199)];
    }
    if (kind == 'agent' && store.panel.value != 'agent') store.unseenAgent.value++;
  }

  void _onTradingEvent(ServerEvent e) {
    final d = e.data;
    switch (e.type) {
      case 'trading.fill':
        final f = TFill.fromJson(d);
        final verb = f.isBuy ? 'Bought' : 'Sold';
        toast('${qtyText(f.qty)} ${f.symbol} @ ${f.price.toStringAsFixed(2)}${f.role != null ? ' · ${f.role!.replaceAll('_', ' ')}' : ''}',
            title: '$verb ${f.symbol}', kind: 'success', ms: 6000, actionLabel: 'Chart', onAction: () {
          store.activeChart.symbol.value = f.symbol;
          store.page.value = 'chart';
        });
        _pushActivity('$verb ${qtyText(f.qty)} ${f.symbol} @ ${f.price.toStringAsFixed(2)}', 'user', f.symbol);
      case 'trading.ticket':
        final t = TTicket.fromJson(d);
        if (t.status == 'pending' && t.source == 'agent' && _seenTickets.add(t.id)) {
          _chime();
          toast(t.rationale ?? '', title: '✦ Agent proposes ${t.summary}', kind: 'alert', ms: 0, actionLabel: 'Review',
              onAction: () => reviewTicket(t));
          _pushActivity('Proposed ${t.summary}', 'agent', t.symbol);
        } else if (t.status == 'error') {
          toast(t.message ?? 'Order failed', title: '${t.summary} failed', kind: 'error', ms: 10000);
        } else if (t.source == 'agent' && t.status == 'working' && _seenTickets.add('${t.id}:sent')) {
          _pushActivity('Order sent: ${t.summary}', 'agent', t.symbol);
        }
      case 'trading.error':
        final code = d['code'].i;
        if (code != null && code >= 2100 && code < 2200) return;
        toast(d['message'].s ?? '', title: 'Broker${code != null ? ' ($code)' : ''}', kind: 'warn', ms: 8000);
    }
  }

  final Set<String> _seenTickets = {};

  void _onEvent(ServerEvent e) {
    final d = e.data;
    if (trade.onEvent(e)) {
      _onTradingEvent(e);
      return;
    }
    switch (e.type) {
      case 'hello':
        // only on the first connection, and only if the agent changed the view while we were away
        if (_firstHello && d['view']['updated_by'].s == 'agent') _applyRemoteView(d['view']);
        _firstHello = false;
        _catchUpInbox();
      case 'view.changed':
        if (d['updated_by'].s == 'agent') {
          _applyRemoteView(d);
          _pushActivity('Switched chart to ${d['symbol'].s} · ${d['interval'].s}', 'agent', d['symbol'].s);
          if (store.page.value != 'chart') store.page.value = 'chart';
        }
      case 'annotation.created':
        final a = Annotation.fromJson(d);
        store.upsertDrawing(a);
        if (a.author == 'agent') _pushActivity('Drew 1 object on ${a.symbol}', 'agent', a.symbol);
      case 'annotation.updated':
        store.upsertDrawing(Annotation.fromJson(d));
      case 'annotation.deleted':
        store.removeDrawing(d['id'].s ?? '');
      case 'analysis.created':
        store.analysesVersion.value++;
        final action = (d['action'].s ?? '').replaceAll('_', ' ').toUpperCase();
        final conf = ((d['confidence'].d ?? 0) * 100).round();
        _pushActivity('Saved analysis: $action ${d['symbol'].s} ($conf%)', d['author'].s == 'agent' ? 'agent' : 'user',
            d['symbol'].s);
        if (d['author'].s == 'agent') {
          toast(d['summary'].s ?? '', title: '✦ $action ${d['symbol'].s} · $conf% confidence', ms: 9000, actionLabel: 'Open',
              onAction: () {
            store.panel.value = 'agent';
            store.page.value = 'chart';
          });
        }
      case 'note.saved' || 'note.deleted':
        store.notesVersion.value++;
        if (e.type == 'note.saved' && d['author'].s == 'agent') {
          _pushActivity('Saved note: ${d['title'].s}', 'agent', d['symbol'].s);
        }
      case 'watchlist.updated' || 'watchlist.deleted':
        if (e.type == 'watchlist.deleted' && d['name'].s == store.watchlist.value) {
          store.watchlist.value = d['renamed_to'].s ?? 'default';
        }
        store.watchlistVersion.value++;
      case 'alert.created' || 'alert.updated' || 'alert.deleted':
        store.loadAlerts();
        if (e.type == 'alert.created' && d['author'].s == 'agent') {
          _pushActivity('Created alert: ${d['description'].s}', 'agent', d['symbol'].s);
        }
      case 'alert.triggered':
        store.loadAlerts();
        store.loadInbox();
        _chime();
        final eventId = d['event_id'].s;
        if (eventId != null) _toastedEvents.add(eventId);
        alertToast(d['description'].s ?? '', symbol: d['symbol'].s ?? '', message: d['message'].s,
            price: d['trigger_price'].d, eventId: eventId);
      case 'portfolio.imported':
        final po = _pageObjects['portfolio'];
        if (po is PortfolioPage) po.onImported();
      case 'claude.system_prompt':
        final cp = _pageObjects['claude'];
        if (cp is ClaudePage) cp.onEvent(e);
        if (d['updated_by'].s == 'agent') {
          toast(d['note'].s ?? 'See the Claude page', title: 'Agent updated its system prompt', ms: 8000, actionLabel: 'Review',
              onAction: () {
            store.page.value = 'claude';
            final p = _pageObjects['claude'];
            if (p is ClaudePage) p.openPrompt();
          });
        }
      case 'claude.accounts':
        final cp = _pageObjects['claude'];
        if (cp is ClaudePage) cp.onEvent(e);
      case 'claude.run' || 'claude.event' || 'claude.agent':
        final cp = _pageObjects['claude'];
        if (cp is ClaudePage) cp.onEvent(e);
        quickChat.onEvent(e);
      case 'inbox.updated':
        if (d['unread'].i != store.inboxUnread.value) store.loadInbox();
      case 'ui.navigate':
        final page = d['page'].s;
        if (page == 'financier') {
          final dest = d['tab'].s;
          final known = dest != null && financierPages.any((p) => p.$1 == dest);
          setMode('financier', destination: known ? dest : null);
          if (known) _fin.navigate(dest);
          _pushActivity('Opened Financier${known ? ' · $dest' : ''} for you', 'agent', null);
          return;
        }
        if (page != null && financierMode) setMode('autobench');
        if (page == 'chart' && d['symbol'].s != null) store.activeChart.symbol.value = d['symbol'].s!;
        if (page == 'screener' && d['screen'].v is Map) {
          store.screenerState.value = Map<String, Object?>.from(d['screen'].v as Map);
        }
        if (page == 'heatmap' && d['period'].s != null) {
          store.heatmapState.value = {...store.heatmapState.value, 'period': d['period'].s};
        }
        if (page != null && isQbenchPage(page)) {
          void go() {
            if (page == 'qlab' && d['symbol'].s != null) store.setPref('qbench.symbol', d['symbol'].s!);
            store.page.value = page;
            final po = _pageObjects[page];
            if (po is QuantLabPage && d['symbol'].s != null) po.showSymbol(d['symbol'].s!);
          }

          if (qbenchOn) {
            go();
          } else {
            toast('The agent wants to show you a QBench page.', title: '✦ QBench', kind: 'alert', ms: 12000,
                actionLabel: 'Show QBench', onAction: () {
              store.setPref('qbench.on', true);
              go();
            });
          }
        } else if (page != null && pages.any((p) => p.$1 == page)) {
          store.page.value = page;
        }
        if (d['watchlist'].s != null) store.watchlist.value = d['watchlist'].s!;
        if (page == 'chart' && d['panel'].s != null) store.panel.value = d['panel'].s;
        final tab = d['tab'].s;
        if (tab != null) {
          final po = _pageObjects[page];
          if (po is TradingPage) {
            po.selectTab(tab);
          } else if (po is JournalPage) {
            po.selectTab(tab);
          } else if (po is PortfolioPage) {
            po.selectTab(tab);
          } else if (po is QSignalsPage) {
            po.selectTab(tab);
          } else if (po is QArbPage) {
            po.selectTab(tab);
          } else if (page == 'qsignals' || page == 'qarb') {
            store.setPref(page == 'qsignals' ? 'qbench.signalsTab' : 'qbench.arbTab', tab);
          } else if (page == 'journal' || page == 'portfolio' || page == 'trading') {
            store.setPref('$page.tab', tab);
          }
        }
        _pushActivity('Opened ${d['panel'].s ?? page ?? 'a page'} for you', 'agent', d['symbol'].s);
      case 'ui.layout':
        if (d['data'].v is Map) {
          store.applyLayout(d['data']);
          if (d['name'].s != null) store.layoutName.value = d['name'].s!;
          if (store.page.value != 'chart') store.page.value = 'chart';
          _pushActivity(d['name'].s != null ? 'Opened layout ${d['name'].s}' : 'Arranged the charts', 'agent', null);
        }
      case 'chart_config.updated':
        final sym = d['symbol'].s;
        if (sym != null) {
          store.reloadConfig(sym);
          if (d['author'].s == 'agent') _pushActivity(d['what'].s ?? 'Changed the chart', 'agent', sym);
        }
      case 'qbench.lab':
        final sym = d['symbol'].s ?? '';
        final ql = _pageObjects['qlab'];
        if (ql is QuantLabPage) ql.onLabEvent(sym);
        dock.onLabEvent(sym);
        if (d['author'].s == 'agent') {
          _pushActivity('Ran the Strategy Lab on $sym${d['best'].s != null ? ' (best: ${d['best'].s})' : ''}', 'agent', sym);
          if (qbenchOn) {
            toast('Best: ${d['best'].s ?? 'no strategy beat data-mining odds'}', title: '✦ Strategy Lab · $sym', ms: 7000,
                actionLabel: 'Open', onAction: () => openQuantLab(sym));
          }
        }
      case 'screens.updated':
        final s = _pageObjects['screener'];
        if (s is ScreenerPage) s.reloadSaved();
    }
  }

  /// After (re)connecting: alerts that fired while no tab was listening and are still unread get a
  /// toast too (one per alert, or a summary when several fired).
  Future<void> _catchUpInbox() async {
    await store.loadInbox();
    final missed = [for (final e in store.inbox.value) if (!e.read && _toastedEvents.add(e.id)) e];
    if (missed.isEmpty) return;
    if (missed.length == 1) {
      final e = missed.single;
      alertToast(e.description, symbol: e.symbol, message: e.message, price: e.price, eventId: e.id, ms: 15000);
    } else {
      final syms = {for (final e in missed) e.symbol}.toList();
      toast('${syms.take(5).join(', ')}${syms.length > 5 ? ' and ${syms.length - 5} more' : ''}',
          title: '⏰ ${missed.length} alerts fired while you were away', kind: 'alert', ms: 15000, actionLabel: 'Open inbox',
          onAction: () {
        final btn = document.querySelector('.inbox-btn');
        if (btn != null) toggleInbox(btn);
      });
    }
  }

  /// A short two-tone chime for triggered alerts (Web Audio; silent if unavailable).
  void _chime() {
    try {
      final ctor = globalContext['AudioContext'] as JSFunction?;
      if (ctor == null) return;
      final ac = ctor.callAsConstructor<JSObject>();
      final now = (ac['currentTime'] as JSNumber).toDartDouble;
      for (final (i, f) in [(0, 880.0), (1, 1320.0)]) {
        final start = now + i * 0.16;
        final osc = ac.callMethod<JSObject>('createOscillator'.toJS);
        final gain = ac.callMethod<JSObject>('createGain'.toJS);
        (osc['frequency'] as JSObject)['value'] = f.toJS;
        final g = gain['gain'] as JSObject;
        g.callMethod('setValueAtTime'.toJS, 0.0001.toJS, start.toJS);
        g.callMethod('exponentialRampToValueAtTime'.toJS, 0.12.toJS, (start + 0.02).toJS);
        g.callMethod('exponentialRampToValueAtTime'.toJS, 0.0001.toJS, (start + 0.25).toJS);
        osc.callMethod('connect'.toJS, gain);
        gain.callMethod('connect'.toJS, ac['destination']);
        osc.callMethod('start'.toJS, start.toJS);
        osc.callMethod('stop'.toJS, (start + 0.3).toJS);
      }
    } catch (_) {}
  }
}
