// The "Index & risk" tab: the portfolio against an index bought with the same money on the same days, the
// sleeves and their cap, drawdown and volatility, R per trade and liquidity. Data: /api/portfolio/metrics.
part of 'portfolio.dart';

const _sleeveNames = {'core': 'Core', 'satellite': 'Satellite', 'untagged': 'Untagged'};
const _tierNames = {'now': 'Now', 'days': 'Days', 'weeks': 'Weeks', 'locked': 'Locked', 'illiquid': 'Illiquid'};

extension _IndexTab on PortfolioPage {
  Future<Object?> _index() async {
    final period = _period == 'custom' ? 'all' : _period;
    final j = await request('/api/portfolio/metrics?period=$period${_acctQ.isEmpty ? '' : '&$_acctQ'}');
    _charts.clear();
    final cur = j['benchmark']['currency'].s ?? j['sleeves']['currency'].s ?? 'USD';
    String m(num? v, {bool sign = false}) => v == null
        ? '–'
        : cur == 'USD'
            ? money(v, sign: sign)
            : '$cur ${sign && v > 0 ? '+' : ''}${v.toStringAsFixed(2)}';
    return h('div.pf-overview.pf-index', [
      h('div.tr-tools', [
        for (final (k, l) in _periods)
          h('button.btn.small${period == k ? '.primary' : ''}', l, {'type': 'button'}, {
            'click': (_) {
              store.setPref('portfolio.period', k);
              _render();
            }
          }),
      ]),
      _versusIndex(j['benchmark'], m),
      _sleevesSection(j['sleeves'], m),
      _riskSection(j['risk'], j['trade_r'], m),
      _tiersSection(j['liquidity'], m),
      _holdingsSection(j['liquidity'], j['settings'], m),
      _capForm(j['settings']),
    ]);
  }

  HTMLElement _reasonLine(String? text) => h('div.check-msg.warn', text ?? '');

  HTMLElement _card(String title, List<(String, String, String?)> rows, {String? note}) => h('div.pf-card', [
        h('b', title),
        for (final (k, v, cls) in rows)
          h('div.jr-fact', [h('span.muted', k), h('span.spacer'), h('span.num${cls == null ? '' : '.$cls'}', v)]),
        if (note != null) h('div.muted.tiny', note),
      ]);

  String? _tone(num? v) => v == null ? null : _cls(v);

  String _pp(num? v) => v == null ? '–' : '${v > 0 ? '+' : ''}${n(v, 2)} pp';

  HTMLElement _versusIndex(J b, String Function(num?, {bool sign}) m) {
    final p = b['portfolio'];
    if (p.v == null) {
      return h('section.jr-section', [h('h3', 'Against the index'), _reasonLine(b['reason'].s)]);
    }
    final benches = [('sp500', 'S&P 500', 'pf-line-spx'), ('global_equity', 'Global equity', 'pf-line-global')];
    final pts = b['series'].list;
    final dates = [for (final x in pts) x['date'].s ?? ''];
    final lines = [
      ('Money put in', 'pf-line-contrib', 'contributed'),
      for (final (k, l, c) in benches)
        if (b['benchmarks'][k]['end_value'].d != null) (l, c, k),
      ('Your portfolio', 'pf-line-nav', 'portfolio'),
    ];
    Element? chart;
    if (pts.length > 1) {
      final values = [for (final (_, _, k) in lines) [for (final x in pts) x[k].d]];
      final c = PerfChart(
        dates: dates,
        lines: [for (var i = 0; i < lines.length; i++) ChartLine(lines[i].$1, lines[i].$2, values[i])],
        axisLabel: (v) => compact(v),
        tip: (i) => [for (var k = 0; k < lines.length; k++) (lines[k].$1, m(values[k][i]), null)],
        height: 240,
      );
      _charts.add(c);
      chart = c.root;
    }
    final head = [
      for (final (k, l, _) in benches)
        if (b['benchmarks'][k]['difference_value'].d != null)
          _kpi('Against $l (${b['benchmarks'][k]['symbol'].s})', m(b['benchmarks'][k]['difference_value'].d, sign: true),
              cls: _tone(b['benchmarks'][k]['difference_value'].d),
              sub: '${_pp(b['benchmarks'][k]['difference_mwr_pp'].d)} money-weighted'),
    ];
    return h('section.jr-section', [
      h('h3', 'Against the index'),
      h('div.muted.tiny', 'The same deposits and withdrawals, put into the fund on the same days (dividends reinvested). '
          '${b['from'].s} → ${b['to'].s}, in ${b['currency'].s}.'),
      if (head.isNotEmpty) h('div.tr-kpis.pf-kpis', head),
      h('div.pf-cards', [
        _card('Your portfolio', [
          ('End value', m(p['end_value'].d), null),
          ('Money-weighted', _pct(p['mwr_pct'].d), _tone(p['mwr_pct'].d)),
          ('Time-weighted', _pct(p['twr_pct'].d), _tone(p['twr_pct'].d)),
          ('Net money in', m(p['net_invested'].d), null),
        ], note: p['mwr_reason'].s),
        for (final (k, l, _) in benches)
          _card('$l · ${b['benchmarks'][k]['symbol'].s}', [
            ('End value', m(b['benchmarks'][k]['end_value'].d), null),
            ('Money-weighted', _pct(b['benchmarks'][k]['mwr_pct'].d), _tone(b['benchmarks'][k]['mwr_pct'].d)),
            ('Time-weighted', _pct(b['benchmarks'][k]['twr_pct'].d), _tone(b['benchmarks'][k]['twr_pct'].d)),
            ('You minus it (TWR)', _pp(b['benchmarks'][k]['difference_twr_pp'].d),
                _tone(b['benchmarks'][k]['difference_twr_pp'].d)),
          ], note: b['benchmarks'][k]['reason'].s ?? b['benchmarks'][k]['moved_note'].s),
      ]),
      if (chart != null) ...[
        h('div.pf-legend', [for (final (l, c, _) in lines) h('span', [h('i.pf-dot.$c'), l])]),
        chart,
      ],
      if (b['note'].s != null) h('div.muted.tiny', b['note'].s),
    ]);
  }

  HTMLElement _sleevesSection(J s, String Function(num?, {bool sign}) m) {
    final cap = s['cap'];
    final level = cap['level'].s;
    return h('section.jr-section', [
      h('h3', 'Sleeves'),
      if (s['reason'].s != null) _reasonLine(s['reason'].s),
      h('div.muted.tiny', s['as_of'].s == null ? '' : 'Holdings ${s['source'].s} ${s['as_of'].s}; returns use today’s tags.'),
      if (level != null) ...[
        h('div.pf-cap.$level', [
          h('b', 'Satellite + untagged ${n(cap['capped_pct'].d, 1)}%'),
          h('span', level == 'over' ? 'over the cap' : level == 'warning' ? 'near the cap' : 'within the cap'),
          h('span.muted', 'warn ${n(cap['warn_pct'].d, 0)}% · hard ${n(cap['hard_pct'].d, 0)}% · orders over it are '
              '${cap['enforce'].b == true ? 'refused' : 'only warned about'}'),
        ]),
        h('div.pf-capbar', [
          h('span.$level', null, {'style': 'width:${(cap['capped_pct'].d ?? 0).clamp(0, 100)}%'}),
          h('i', null, {'style': 'left:${(cap['warn_pct'].d ?? 0).clamp(0, 100)}%'}),
          h('i.hard', null, {'style': 'left:${(cap['hard_pct'].d ?? 0).clamp(0, 100)}%'}),
        ]),
      ] else
        _reasonLine(cap['reason'].s),
      h('div.pf-cards', [
        for (final r in s['sleeves'].list)
          _card(_sleeveNames[r['sleeve'].s] ?? '', [
            ('Value', m(r['value'].d), null),
            ('Share', r['share_pct'].d == null ? '–' : '${n(r['share_pct'].d, 1)}%', null),
            ('On cost (open)', _pct(r['open_return_pct'].d), _tone(r['open_return_pct'].d)),
            ('Time-weighted', _pct(r['return_pct'].d), _tone(r['return_pct'].d)),
            ('Volatility', r['volatility_pct'].d == null ? '–' : '${n(r['volatility_pct'].d, 1)}%', null),
            ('Max drawdown', _pct(r['max_drawdown_pct'].d), null),
          ], note: [
            if (r['holdings'].list.isNotEmpty) r['holdings'].list.map((x) => x.s).join(', '),
            if (r['from'].s != null) 'from ${r['from'].s} to ${r['to'].s}',
            ?(r['reason'].s ?? r['return_reason'].s ?? r['risk_reason'].s),
          ].join(' · ')),
        _card('Cash', [('Value', m(s['cash'].d), null)]),
      ]),
    ]);
  }

  HTMLElement _riskSection(J r, J t, String Function(num?, {bool sign}) m) {
    final dd = r['drawdown'];
    final series = r['series'].list;
    Element? chart;
    if (series.length > 2 && dd.v != null) {
      final values = [for (final x in series) x['drawdown_pct'].d];
      final c = PerfChart(
        dates: [for (final x in series) x['date'].s ?? ''],
        lines: [ChartLine('Drawdown', 'pf-line-dd', values)],
        axisLabel: (v) => '${v.toStringAsFixed(0)}%',
        tip: (i) => [
          ('Drawdown', _pct(values[i]), null),
          ('Volatility 30d', series[i]['vol30_pct'].d == null ? '–' : '${n(series[i]['vol30_pct'].d, 1)}%', null),
          ('Volatility 90d', series[i]['vol90_pct'].d == null ? '–' : '${n(series[i]['vol90_pct'].d, 1)}%', null),
        ],
        includeZero: true,
        height: 140,
      );
      _charts.add(c);
      chart = c.root;
    }
    HTMLElement vol(String k, String label) {
      final v = r['volatility'][k];
      return _kpi(label, v['annualized_pct'].d == null ? '–' : '${n(v['annualized_pct'].d, 1)}%',
          sub: v['reason'].s ?? 'annualised');
    }

    return h('section.jr-section', [
      h('h3', 'Risk'),
      if (r['reason'].s != null) _reasonLine(r['reason'].s) else h('div.muted.tiny', 'Deposits and withdrawals are taken out first.'),
      h('div.tr-kpis.pf-kpis', [
        _kpi('Max drawdown', _pct(dd['max_drawdown_pct'].d), sub: r['drawdown_reason'].s ?? (dd.v == null ? null : m(dd['max_drawdown_value'].d))),
        _kpi('Peak → trough', dd['peak_date'].s ?? '–', sub: dd['trough_date'].s == null ? null : 'to ${dd['trough_date'].s}'),
        _kpi('Recovered', dd['recovery_date'].s ?? (dd['trough_date'].s == null ? '–' : 'not yet')),
        vol('d30', 'Volatility 30d'),
        vol('d90', 'Volatility 90d'),
        _kpi('Average R', t['avg_r'].d == null ? '–' : '${n(t['avg_r'].d, 2)}R',
            sub: '${t['with_planned_stop'].i ?? 0} with a planned stop · ${t['without_planned_stop'].i ?? 0} without',
            tip: 'Net profit of a closed trade over the money at risk to the stop planned at entry'),
        _kpi('Expectancy per trade', m(t['expectancy'].d, sign: true), cls: _tone(t['expectancy'].d),
            sub: t['expectancy_r'].d == null
                ? 'all ${t['closed_trades'].i ?? 0} closed trades'
                : 'with stops: ${m(t['expectancy_with_stop'].d, sign: true)} = ${n(t['expectancy_r'].d, 2)}R'),
      ]),
      if (dd['note'].s != null) h('div.muted.tiny', dd['note'].s),
      ?chart,
    ]);
  }

  HTMLElement _tiersSection(J l, String Function(num?, {bool sign}) m) => h('section.jr-section', [
        h('h3', 'How fast it can be turned into cash'),
        h('div.pf-cards.pf-tiers', [
          for (final t in l['tiers'].list)
            _card(_tierNames[t['tier'].s] ?? '', [
              (t['share_pct'].d == null ? '–' : '${n(t['share_pct'].d, 1)}%', m(t['value'].d), null),
            ]),
        ]),
      ]);

  Future<void> _saveSettings(Map<String, Object?> body) async {
    try {
      await request('/api/portfolio/settings', method: 'POST', body: body);
    } catch (e) {
      toast('$e', kind: 'error');
    }
    await _render();
  }

  HTMLElement _holdingsSection(J l, J settings, String Function(num?, {bool sign}) m) {
    final account = l['account'].s ?? '';
    final held = l['holdings'].list.where((x) => x['asset_class'].s != 'CASH').toList();
    HTMLElement pick(String label, Map<String, String> options, String value, void Function(String) change) {
      final sel = h('select.input.small', [
        for (final e in options.entries) h('option', e.value, {'value': e.key, if (e.key == value) 'selected': ''}),
      ], {'aria-label': label}) as HTMLSelectElement;
      sel.addEventListener('change', ((Event _) => change(sel.value)).toJS);
      return sel;
    }

    return h('section.jr-section', [
      h('h3', 'Tags'),
      if (held.isEmpty) h('div.muted.small', l['reason'].s ?? 'No holdings'),
      for (final x in held)
        () {
          final sym = x['symbol'].s ?? '', key = '$account:$sym';
          final only = settings['sleeves_by_position'][key].v != null || settings['tiers_by_position'][key].v != null;
          final box = h('input', null, {'type': 'checkbox', if (only) 'checked': ''}) as HTMLInputElement;
          // a change applies to the symbol everywhere, or with the box ticked to this account's position only
          void save(String kind, String v) => _saveSettings(box.checked
              ? {'${kind}_by_position': {key: v}}
              : {'${kind}_by_symbol': {sym: v}, '${kind}_by_position': {key: null}});
          box.addEventListener('change', ((Event _) {
            if (!box.checked) _saveSettings({'sleeves_by_position': {key: null}, 'tiers_by_position': {key: null}});
          }).toJS);
          return h('div.pf-tag', [
            h('b', sym),
            h('span.num.muted', m(x['value'].d)),
            h('span.spacer'),
            pick('Sleeve of $sym', _sleeveNames, x['sleeve'].s ?? 'untagged', (v) => save('sleeves', v)),
            pick('Liquidity of $sym', _tierNames, x['tier'].s ?? 'illiquid', (v) => save('tiers', v)),
            h('label.tiny.muted', [box, ' this account only']),
          ]);
        }(),
    ]);
  }

  HTMLElement _capForm(J s) {
    HTMLInputElement input(String value, String label, {bool number = true}) => h('input.input.small', null, {
          'value': value,
          'aria-label': label,
          if (number) 'type': 'number',
          if (number) 'step': 'any',
        }) as HTMLInputElement;
    final warn = input(n(s['satellite_warn_pct'].d, 0), 'Warning level %');
    final hard = input(n(s['satellite_hard_pct'].d, 0), 'Hard level %');
    final spx = input(s['sp500']['symbol'].s ?? '', 'S&P 500 fund', number: false);
    final global = input(s['global_equity']['symbol'].s ?? '', 'Global equity fund', number: false);
    final enforce = h('input', null, {'type': 'checkbox', if (s['satellite_enforce'].b == true) 'checked': ''}) as HTMLInputElement;
    Map<String, Object?> fund(String key, HTMLInputElement el) =>
        {'symbol': el.value, 'currency': s[key]['currency'].s ?? 'USD'};
    return h('section.jr-section', [
      h('h3', 'Cap and index funds'),
      h('div.pf-form', [
        h('label', ['Warn at %', warn]),
        h('label', ['Hard level %', hard]),
        h('label', ['S&P 500 fund', spx]),
        h('label', ['Global equity fund', global]),
      ]),
      h('label.small', [enforce, ' Refuse orders that take satellite + untagged above the hard level (closing always allowed)']),
      h('div', h('button.btn.small.primary', 'Save', {'type': 'button'}, {
        'click': (_) => _saveSettings({
              'satellite_warn_pct': double.tryParse(warn.value),
              'satellite_hard_pct': double.tryParse(hard.value),
              'satellite_enforce': enforce.checked,
              'sp500': fund('sp500', spx),
              'global_equity': fund('global_equity', global),
            }),
      })),
    ]);
  }
}
