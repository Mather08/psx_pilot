import 'package:flutter/material.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:psx_picks/main.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  testWidgets('home shows the bundled picks, quantities and the disclaimer', (tester) async {
    SharedPreferences.setMockInitialValues({'budget': '30000', 'max_stocks': 3, 'picks_url': ''});
    FlutterSecureStorage.setMockInitialValues({});
    tester.view.physicalSize = const Size(1080, 12000);
    tester.view.devicePixelRatio = 2.5;
    addTearDown(tester.view.reset);

    await tester.pumpWidget(const PsxPicksApp());
    // the sample asset loads with real I/O: let it finish outside the fake clock
    for (var i = 0; i < 20 && find.byType(StockCard).evaluate().isEmpty; i++) {
      await tester.runAsync(() => Future.delayed(const Duration(milliseconds: 100)));
      await tester.pump();
    }
    await tester.pumpAndSettle();

    expect(find.textContaining('PSX data of'), findsOneWidget);
    expect(find.textContaining('not investment advice'), findsOneWidget);
    expect(find.textContaining('Source: bundled sample'), findsOneWidget);
    expect(find.text('Buy limit'), findsNWidgets(3));
    expect(find.textContaining('Quantity:'), findsNWidgets(3));
    expect(find.textContaining('of Rs 10,000'), findsNWidgets(3)); // 30,000 split over 3 stocks

    await tester.tap(find.text('Day trade'));
    await tester.pumpAndSettle();
    expect(find.text('Buy only if open'), findsNWidgets(3));
    expect(find.textContaining('furthest below its limit'), findsOneWidget);

    // choose one industry: only its stocks remain
    await tester.tap(find.widgetWithText(FilterChip, 'CEMENT'));
    await tester.pumpAndSettle();
    expect(find.text('Industries: 1 chosen'), findsOneWidget);
    expect(find.byType(StockCard), findsNWidgets(3));
    final cards = tester.widgetList<StockCard>(find.byType(StockCard));
    expect(cards.every((c) => c.stock.sector == 'CEMENT'), isTrue);
  });
}
