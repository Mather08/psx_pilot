import 'package:flutter/material.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'picks.dart';

void main() => runApp(const PsxPicksApp());

class PsxPicksApp extends StatelessWidget {
  const PsxPicksApp({super.key});
  @override
  Widget build(BuildContext context) => MaterialApp(
        title: 'PSX Picks',
        debugShowCheckedModeBanner: false,
        theme: ThemeData(colorSchemeSeed: const Color(0xFF1B6B4A), useMaterial3: true),
        home: const HomePage(),
      );
}

enum Mode { swing, day }

String rs(double v) => 'Rs ${v.toStringAsFixed(2)}';
String pct(double? v) => v == null ? '–' : '${v >= 0 ? '+' : ''}${v.toStringAsFixed(2)}%';
String money(double v) {
  final s = v.round().toString();
  final b = StringBuffer();
  for (var i = 0; i < s.length; i++) {
    if (i > 0 && (s.length - i) % 3 == 0) b.write(',');
    b.write(s[i]);
  }
  return 'Rs $b';
}

/// Shares affordable from [allocation] at [price], including the buying cost.
int quantity(double allocation, double price, double costPerSide) =>
    price <= 0 ? 0 : (allocation / (price * (1 + costPerSide / 100))).floor();

class HomePage extends StatefulWidget {
  const HomePage({super.key});
  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  final repo = PicksRepo();
  final budgetCtl = TextEditingController();
  Picks? picks;
  String? error;
  bool loading = true;
  Set<String> sectors = {};
  int maxStocks = 3;
  Mode mode = Mode.swing;

  @override
  void initState() {
    super.initState();
    _restore().then((_) => _load());
  }

  Future<void> _restore() async {
    final p = await SharedPreferences.getInstance();
    budgetCtl.text = p.getString('budget') ?? '50000';
    sectors = (p.getStringList('sectors') ?? const []).toSet();
    maxStocks = p.getInt('max_stocks') ?? 3;
    mode = p.getString('mode') == 'day' ? Mode.day : Mode.swing;
  }

  Future<void> _save() async {
    final p = await SharedPreferences.getInstance();
    await p.setString('budget', budgetCtl.text);
    await p.setStringList('sectors', sectors.toList());
    await p.setInt('max_stocks', maxStocks);
    await p.setString('mode', mode.name);
  }

  Future<void> _load() async {
    setState(() => loading = true);
    final (p, err) = await repo.load();
    setState(() {
      picks = p;
      error = err;
      loading = false;
      sectors = sectors.where(p.sectorsScored.contains).toSet();
    });
  }

  double get budget => double.tryParse(budgetCtl.text.replaceAll(',', '')) ?? 0;

  List<Stock> get shown {
    final p = picks;
    if (p == null) return [];
    final xs = p.stocks
        .where((s) => sectors.isEmpty || sectors.contains(s.sector))
        .where((s) => mode == Mode.swing ? s.swing != null : s.day != null)
        .toList();
    if (mode == Mode.swing) {
      xs.sort((a, b) {
        final c = (b.swing!.strength ?? 0).compareTo(a.swing!.strength ?? 0);
        return c != 0 ? c : (b.score ?? 0).compareTo(a.score ?? 0);
      });
    } else {
      // easiest to trigger first: the smallest gap-down needed (also the highest expected move at a flat open)
      xs.sort((a, b) => (b.day!.gapNeededPct ?? -99).compareTo(a.day!.gapNeededPct ?? -99));
    }
    return xs.take(maxStocks).toList();
  }

  void _set(VoidCallback f) => setState(() {
        f();
        _save();
      });

  @override
  Widget build(BuildContext context) {
    final p = picks;
    final list = shown;
    final perStock = list.isEmpty ? 0.0 : budget / list.length;
    return Scaffold(
      appBar: AppBar(
        title: const Text('PSX Picks'),
        actions: [
          IconButton(icon: const Icon(Icons.refresh), tooltip: 'Refresh', onPressed: _load),
          IconButton(
              icon: const Icon(Icons.settings),
              tooltip: 'Data source',
              onPressed: () async {
                final changed = await Navigator.push<bool>(
                    context, MaterialPageRoute(builder: (_) => SettingsPage(repo: repo)));
                if (changed == true) _load();
              }),
        ],
      ),
      body: loading && p == null
          ? const Center(child: CircularProgressIndicator())
          : RefreshIndicator(
              onRefresh: _load,
              child: ListView(
                padding: const EdgeInsets.all(12),
                children: [
                  if (p != null) _header(p),
                  if (error != null) _banner(error!, Colors.orange),
                  if (p != null && p.stale)
                    _banner('These picks are from ${p.dataDate}: today\'s run has not published yet.', Colors.orange),
                  _disclaimer(p),
                  const SizedBox(height: 8),
                  _controls(p),
                  const SizedBox(height: 8),
                  if (mode == Mode.day && p != null) _dayInfo(p),
                  if (list.isEmpty)
                    const Padding(
                      padding: EdgeInsets.all(24),
                      child: Text('No suggestions for the chosen industries today.', textAlign: TextAlign.center),
                    ),
                  ..._grouped(list, perStock, p),
                  const SizedBox(height: 24),
                ],
              ),
            ),
    );
  }

  Widget _header(Picks p) => Card(
        child: Padding(
          padding: const EdgeInsets.all(12),
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text('For ${p.forTradingDay}', style: Theme.of(context).textTheme.titleLarge),
            Text('PSX data of ${p.dataDate} · generated ${p.generatedAt.replaceFirst('T', ' ')}'),
            Text('Source: ${p.source}', style: Theme.of(context).textTheme.bodySmall),
          ]),
        ),
      );

  Widget _banner(String text, Color c) => Card(
        color: c.withValues(alpha: 0.15),
        child: Padding(padding: const EdgeInsets.all(10), child: Text(text)),
      );

  Widget _disclaimer(Picks? p) => Card(
        color: Theme.of(context).colorScheme.errorContainer.withValues(alpha: 0.5),
        child: Padding(
          padding: const EdgeInsets.all(10),
          child: Text(
            'Rules-based suggestions, not investment advice. '
            '${p?.disclaimer ?? ''} This app places no orders: you enter them yourself in JS Invest Pro.',
            style: Theme.of(context).textTheme.bodySmall,
          ),
        ),
      );

  Widget _controls(Picks? p) {
    final all = p?.sectorsScored ?? const <String>[];
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          SegmentedButton<Mode>(
            segments: const [
              ButtonSegment(value: Mode.swing, label: Text('Swing 2–10 days'), icon: Icon(Icons.trending_up)),
              ButtonSegment(value: Mode.day, label: Text('Day trade'), icon: Icon(Icons.wb_sunny_outlined)),
            ],
            selected: {mode},
            onSelectionChanged: (s) => _set(() => mode = s.first),
          ),
          const SizedBox(height: 12),
          Row(children: [
            Expanded(
              child: TextField(
                controller: budgetCtl,
                keyboardType: TextInputType.number,
                decoration: const InputDecoration(labelText: 'Budget', prefixText: 'Rs ', border: OutlineInputBorder()),
                onChanged: (_) => _set(() {}),
              ),
            ),
            const SizedBox(width: 12),
            Column(children: [
              const Text('Max stocks'),
              Row(children: [
                IconButton(
                    onPressed: maxStocks > 1 ? () => _set(() => maxStocks--) : null, icon: const Icon(Icons.remove)),
                Text('$maxStocks', style: Theme.of(context).textTheme.titleMedium),
                IconButton(
                    onPressed: maxStocks < 10 ? () => _set(() => maxStocks++) : null, icon: const Icon(Icons.add)),
              ]),
            ]),
          ]),
          const SizedBox(height: 8),
          Text(sectors.isEmpty ? 'Industries: all (tap to choose)' : 'Industries: ${sectors.length} chosen'),
          Wrap(spacing: 6, children: [
            for (final s in all)
              FilterChip(
                label: Text(s, style: const TextStyle(fontSize: 12)),
                selected: sectors.contains(s),
                onSelected: (on) => _set(() => on ? sectors.add(s) : sectors.remove(s)),
              ),
          ]),
        ]),
      ),
    );
  }

  Widget _dayInfo(Picks p) => Card(
        child: Padding(
          padding: const EdgeInsets.all(10),
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            if (p.dayPaused)
              const Text('The day model is PAUSED: its recent picks lost money. No day rules today.',
                  style: TextStyle(fontWeight: FontWeight.bold)),
            Text('Each rule applies only if the stock opens at or below its limit (market assumed to open flat). '
                '${p.dayPriority} Sell before the close. Don\'t chase above the limit.',
                style: Theme.of(context).textTheme.bodySmall),
            if (p.dayNote.isNotEmpty) Text(p.dayNote, style: Theme.of(context).textTheme.bodySmall),
          ]),
        ),
      );

  List<Widget> _grouped(List<Stock> list, double perStock, Picks? p) {
    final out = <Widget>[];
    final bySector = <String, List<Stock>>{};
    for (final s in list) {
      bySector.putIfAbsent(s.sector, () => []).add(s);
    }
    for (final e in bySector.entries) {
      out.add(Padding(
        padding: const EdgeInsets.fromLTRB(4, 12, 4, 4),
        child: Text(e.key, style: Theme.of(context).textTheme.titleSmall),
      ));
      for (final s in e.value) {
        out.add(StockCard(stock: s, mode: mode, allocation: perStock, costPerSide: p?.costPerSide ?? 0.25));
      }
    }
    return out;
  }
}

class StockCard extends StatelessWidget {
  final Stock stock;
  final Mode mode;
  final double allocation, costPerSide;
  const StockCard(
      {super.key, required this.stock, required this.mode, required this.allocation, required this.costPerSide});

  @override
  Widget build(BuildContext context) {
    final t = Theme.of(context).textTheme;
    final sw = stock.swing, dy = stock.day;
    final entry = mode == Mode.swing ? sw!.entryLimit : dy!.entryLimit;
    final qty = quantity(allocation, entry, costPerSide);
    final cost = qty * entry * (1 + costPerSide / 100);
    final rows = <(String, String)>[
      if (mode == Mode.swing) ...[
        ('Buy limit', '${rs(sw!.entryLimit)}  (zone ${rs(sw.entryLow)} – ${rs(sw.entryLimit)})'),
        ('Target (sell)', '${rs(sw.target)}  ${pct(sw.expectedMovePct)}'),
        ('Stop-loss', '${rs(sw.stopLoss)}  (−${sw.riskPct?.toStringAsFixed(1)}%)'),
        ('After costs', '${pct(sw.netAfterCostsPct)} if the target is reached'),
      ] else ...[
        ('Buy only if open', '${dy!.condition} ${rs(dy.entryLimit)}  (${pct(dy.gapNeededPct)} vs ${rs(dy.refClose ?? 0)})'),
        ('Stop-loss', rs(dy.stopLoss)),
        ('Exit', dy.exit),
        ('Expected', '${pct(dy.expectedAtLimit)} at the limit (${pct(dy.netAtLimit)} after costs); more if it opens lower'),
      ],
    ];
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Row(children: [
            Text(stock.symbol, style: t.titleMedium?.copyWith(fontWeight: FontWeight.bold)),
            const SizedBox(width: 8),
            Expanded(child: Text(stock.name, style: t.bodySmall, overflow: TextOverflow.ellipsis)),
            Chip(
                label: Text('${stock.rating} ${stock.score?.toStringAsFixed(0) ?? ''}'),
                visualDensity: VisualDensity.compact),
          ]),
          Text('Last close ${rs(stock.lastClose ?? 0)} on ${stock.dataDate ?? '?'}', style: t.bodySmall),
          const SizedBox(height: 6),
          for (final (k, v) in rows)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 1),
              child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
                SizedBox(width: 118, child: Text(k, style: t.bodySmall)),
                Expanded(child: Text(v, style: t.bodyMedium)),
              ]),
            ),
          const Divider(),
          Text(
            qty > 0
                ? 'Quantity: $qty shares ≈ ${money(cost)} incl. ${costPerSide.toStringAsFixed(2)}% costs (of ${money(allocation)})'
                : 'Budget share ${money(allocation)} is less than one share',
            style: t.bodyMedium?.copyWith(fontWeight: FontWeight.w600),
          ),
          const SizedBox(height: 4),
          Text(mode == Mode.swing ? sw!.reason : dy!.reason, style: t.bodySmall),
          if (mode == Mode.swing) Text(sw!.hold, style: t.bodySmall),
        ]),
      ),
    );
  }
}

class SettingsPage extends StatefulWidget {
  final PicksRepo repo;
  const SettingsPage({super.key, required this.repo});
  @override
  State<SettingsPage> createState() => _SettingsPageState();
}

class _SettingsPageState extends State<SettingsPage> {
  final ctl = TextEditingController();
  final tokenCtl = TextEditingController();
  bool showToken = false;

  @override
  void initState() {
    super.initState();
    widget.repo.url().then((u) => setState(() => ctl.text = u));
    widget.repo.token().then((t) => setState(() => tokenCtl.text = t));
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Data source')),
        body: ListView(
          padding: const EdgeInsets.all(16),
          children: [
            const Text('URL of latest.json published by the daily GitHub Action, for example:\n'
                'https://raw.githubusercontent.com/<user>/<repo>/main/data/latest.json\n\n'
                'Leave empty to use the sample bundled with the app.'),
            const SizedBox(height: 12),
            TextField(
              controller: ctl,
              decoration: const InputDecoration(border: OutlineInputBorder(), labelText: 'Picks URL'),
              keyboardType: TextInputType.url,
              maxLines: 3,
              minLines: 1,
            ),
            const SizedBox(height: 20),
            Text('GitHub token (private repo)', style: Theme.of(context).textTheme.titleSmall),
            const SizedBox(height: 4),
            Text(
              'On github.com: Settings → Developer settings → Personal access tokens → Fine-grained tokens → '
              'Generate new token. Repository access: only this repo. Permissions: Contents → Read-only. '
              'Pick an expiry date. The token is stored encrypted on this phone and only sent to GitHub. '
              'Leave empty for a public repo.',
              style: Theme.of(context).textTheme.bodySmall,
            ),
            const SizedBox(height: 8),
            TextField(
              controller: tokenCtl,
              obscureText: !showToken,
              autocorrect: false,
              enableSuggestions: false,
              decoration: InputDecoration(
                border: const OutlineInputBorder(),
                labelText: 'Token (github_pat_…)',
                suffixIcon: IconButton(
                  icon: Icon(showToken ? Icons.visibility_off : Icons.visibility),
                  onPressed: () => setState(() => showToken = !showToken),
                ),
              ),
            ),
            const SizedBox(height: 16),
            FilledButton(
              onPressed: () async {
                await widget.repo.setUrl(ctl.text);
                await widget.repo.setToken(tokenCtl.text);
                if (context.mounted) Navigator.pop(context, true);
              },
              child: const Text('Save'),
            ),
          ],
        ),
      );
}
