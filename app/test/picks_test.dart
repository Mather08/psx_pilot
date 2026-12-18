import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:psx_picks/main.dart';
import 'package:psx_picks/picks.dart';

void main() {
  test('bundled sample parses', () {
    final j = jsonDecode(File('assets/sample_latest.json').readAsStringSync());
    final p = Picks.fromJson(j, 'test');
    expect(p.dataDate, isNotEmpty);
    expect(p.stocks, isNotEmpty);
    expect(p.stocks.any((s) => s.swing != null || s.day != null), isTrue);
    for (final s in p.stocks.where((s) => s.swing != null)) {
      expect(s.swing!.stopLoss, lessThan(s.swing!.entryLimit));
      expect(s.swing!.target, greaterThan(s.swing!.entryLimit));
    }
  });

  test('quantity includes the buying cost', () {
    expect(quantity(10000, 100, 0.25), 99); // 100 shares would cost 10,025
    expect(quantity(50, 100, 0.25), 0);
  });

  test('raw GitHub URLs map to the contents API', () {
    expect(apiUriFor('https://raw.githubusercontent.com/Mather08/psx_pilot/main/data/latest.json').toString(),
        'https://api.github.com/repos/Mather08/psx_pilot/contents/data/latest.json?ref=main');
    expect(apiUriFor('https://raw.githubusercontent.com/a/b/refs/heads/dev/x.json').toString(),
        'https://api.github.com/repos/a/b/contents/x.json?ref=dev');
    expect(apiUriFor('https://example.com/latest.json').toString(), 'https://example.com/latest.json');
  });
}
