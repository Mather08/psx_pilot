// Data model for data/latest.json written by run_daily.py, plus fetching and caching.
import 'dart:convert';

import 'package:flutter/services.dart' show rootBundle;
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';

/// Override at build time: flutter build apk --dart-define=PICKS_URL=https://raw.githubusercontent.com/...
const defaultPicksUrl = String.fromEnvironment('PICKS_URL',
    defaultValue: 'https://raw.githubusercontent.com/Mather08/psx_pilot/main/data/latest.json');

/// A private repo's file can't be read from raw.githubusercontent.com with a fine-grained token,
/// so with a token, raw URLs go through the GitHub contents API instead (same file, raw bytes).
/// https://raw.githubusercontent.com/OWNER/REPO/BRANCH/PATH -> https://api.github.com/repos/OWNER/REPO/contents/PATH?ref=BRANCH
Uri apiUriFor(String url) {
  final u = Uri.parse(url);
  if (u.host != 'raw.githubusercontent.com' || u.pathSegments.length < 4) return u;
  final seg = u.pathSegments;
  final branch = seg[2] == 'refs' && seg.length > 5 && seg[3] == 'heads' ? seg[4] : seg[2];
  final path = seg.skip(seg[2] == 'refs' ? 5 : 3).join('/');
  return Uri.https('api.github.com', '/repos/${seg[0]}/${seg[1]}/contents/$path', {'ref': branch});
}
const sampleAsset = 'assets/sample_latest.json';

double? _d(dynamic v) => v == null ? null : (v as num).toDouble();

class SwingPlan {
  final double entryLow, entryLimit, target, stopLoss;
  final double? expectedMovePct, netAfterCostsPct, riskPct, strength;
  final String hold, reason;
  SwingPlan.fromJson(Map<String, dynamic> j)
      : entryLow = _d(j['entry_low'])!,
        entryLimit = _d(j['entry_limit'])!,
        target = _d(j['target'])!,
        stopLoss = _d(j['stop_loss'])!,
        expectedMovePct = _d(j['expected_move_pct']),
        netAfterCostsPct = _d(j['net_after_costs_pct']),
        riskPct = _d(j['risk_pct']),
        strength = _d(j['setup_strength']),
        hold = j['hold'] ?? '',
        reason = j['reason'] ?? '';
}

class DayRule {
  final String condition, rule, reason, exit;
  final double entryLimit, stopLoss;
  final double? refClose, gapNeededPct, expectedFlat, expectedAtLimit, netAtLimit;
  DayRule.fromJson(Map<String, dynamic> j)
      : condition = j['open_condition'] ?? 'at or below',
        rule = j['rule'] ?? '',
        reason = j['reason'] ?? '',
        exit = j['exit'] ?? '',
        entryLimit = _d(j['entry_limit'])!,
        stopLoss = _d(j['stop_loss'])!,
        refClose = _d(j['ref_close']),
        gapNeededPct = _d(j['gap_needed_pct']),
        expectedFlat = _d(j['expected_pct_flat_open']),
        expectedAtLimit = _d(j['expected_pct_at_limit']),
        netAtLimit = _d(j['net_after_costs_at_limit_pct']);
}

class Stock {
  final String symbol, name, sector, rating;
  final String? dataDate;
  final double? lastClose, score, fairValue, upsidePct, dailyVolPct, avgTradedValue;
  final SwingPlan? swing;
  final DayRule? day;
  Stock.fromJson(Map<String, dynamic> j)
      : symbol = j['symbol'],
        name = j['name'] ?? '',
        sector = j['sector'] ?? '',
        rating = j['rating'] ?? '',
        dataDate = j['data_date'],
        lastClose = _d(j['last_close']),
        score = _d(j['score']),
        fairValue = _d(j['fair_value']),
        upsidePct = _d(j['upside_pct']),
        dailyVolPct = _d(j['daily_vol_pct']),
        avgTradedValue = _d(j['avg_traded_value']),
        swing = j['swing'] == null ? null : SwingPlan.fromJson(j['swing']),
        day = j['day'] == null ? null : DayRule.fromJson(j['day']);
}

class Picks {
  final String dataDate, forTradingDay, generatedAt, disclaimer, dayNote, dayPriority;
  final bool stale, dayPaused;
  final double costPerSide;
  final String? dayModelSummary;
  final List<String> sectorsScored;
  final List<Stock> stocks;
  final String source; // where this copy came from (URL, cache, sample)

  Picks.fromJson(Map<String, dynamic> j, this.source)
      : dataDate = j['data_date'] ?? '',
        forTradingDay = j['for_trading_day'] ?? '',
        generatedAt = j['generated_at'] ?? '',
        disclaimer = j['disclaimer'] ?? '',
        dayNote = j['day_rule']?['note'] ?? '',
        dayPriority = j['day_rule']?['priority'] ?? '',
        dayModelSummary = j['day_rule']?['model']?['summary'],
        dayPaused = j['day_rule']?['model']?['paused'] == true,
        stale = j['stale'] == true,
        costPerSide = _d(j['cost_pct_per_side']) ?? 0.25,
        sectorsScored = List<String>.from(j['sectors_scored'] ?? const []),
        stocks = [
          for (final xs in (j['sectors'] as Map<String, dynamic>).values)
            for (final x in xs as List) Stock.fromJson(x as Map<String, dynamic>)
        ];
}

class PicksRepo {
  static const _kUrl = 'picks_url', _kCache = 'picks_cache', _kToken = 'github_token';
  static const _secure = FlutterSecureStorage();

  /// GitHub token for a private repo, kept in Android's encrypted storage (Keystore).
  Future<String> token() async => (await _secure.read(key: _kToken)) ?? '';

  Future<void> setToken(String t) async =>
      t.trim().isEmpty ? _secure.delete(key: _kToken) : _secure.write(key: _kToken, value: t.trim());

  Future<String> url() async =>
      (await SharedPreferences.getInstance()).getString(_kUrl) ?? defaultPicksUrl;

  Future<void> setUrl(String u) async =>
      (await SharedPreferences.getInstance()).setString(_kUrl, u.trim());

  /// Latest picks: from the URL if set (cached for offline use), else the bundled sample.
  /// Returns the picks and, if the download failed, the error message.
  Future<(Picks, String?)> load() async {
    final prefs = await SharedPreferences.getInstance();
    final u = await url();
    if (u.isEmpty) {
      return (Picks.fromJson(jsonDecode(await rootBundle.loadString(sampleAsset)), 'bundled sample'), null);
    }
    final tok = await token();
    try {
      final Uri uri;
      final headers = <String, String>{};
      if (tok.isNotEmpty) {
        uri = apiUriFor(u);
        headers['Authorization'] = 'Bearer $tok';
        if (uri.host == 'api.github.com') {
          headers['Accept'] = 'application/vnd.github.raw+json';
          headers['X-GitHub-Api-Version'] = '2022-11-28';
        }
      } else {
        // cache-buster: raw.githubusercontent.com caches files for ~5 minutes
        final base = Uri.parse(u);
        uri = base.replace(queryParameters: {
          ...base.queryParameters,
          't': '${DateTime.now().millisecondsSinceEpoch ~/ 60000}'
        });
      }
      final r = await http.get(uri, headers: headers).timeout(const Duration(seconds: 20));
      if (r.statusCode != 200) {
        if (tok.isEmpty && r.statusCode == 404) throw 'HTTP 404: a private repo needs a GitHub token in Data source';
        if (r.statusCode == 401) throw 'HTTP 401: the GitHub token is wrong or has expired';
        if (tok.isNotEmpty && (r.statusCode == 403 || r.statusCode == 404)) {
          throw 'HTTP ${r.statusCode}: the token can\'t read this repo (needs Contents: Read-only on it)';
        }
        throw 'HTTP ${r.statusCode}';
      }
      final body = utf8.decode(r.bodyBytes);
      final p = Picks.fromJson(jsonDecode(body), u);
      await prefs.setString(_kCache, body);
      return (p, null);
    } catch (e) {
      final cached = prefs.getString(_kCache);
      final msg = 'Could not download picks ($e).';
      if (cached != null) return (Picks.fromJson(jsonDecode(cached), 'saved copy'), '$msg Showing the saved copy.');
      return (
        Picks.fromJson(jsonDecode(await rootBundle.loadString(sampleAsset)), 'bundled sample'),
        '$msg Showing the bundled sample.'
      );
    }
  }
}
