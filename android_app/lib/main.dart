import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

const red = Color(0xffff160c);
const cream = Color(0xffffc99d);

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  SystemChrome.setPreferredOrientations([DeviceOrientation.portraitUp]);
  runApp(const ChessApp());
}

class ChessApp extends StatelessWidget {
  const ChessApp({super.key});

  @override
  Widget build(BuildContext context) => MaterialApp(
        title: 'XiangQi GUI',
        debugShowCheckedModeBanner: false,
        theme: ThemeData(
          colorScheme: ColorScheme.fromSeed(seedColor: red),
          textTheme: ThemeData.light().textTheme.apply(
                bodyColor: red,
                displayColor: red,
              ),
        ),
        home: const Home(),
      );
}

class ApiException implements Exception {
  ApiException(this.message);
  final String message;

  @override
  String toString() => message;
}

Uri? parsePiAddress(String input) {
  final value = input.trim();
  if (value.isEmpty || RegExp(r'\s').hasMatch(value)) return null;
  final text = value.contains('://') ? value : 'http://$value';
  final address = Uri.tryParse(text);
  if (address == null || address.scheme != 'http' || address.host.isEmpty ||
      address.userInfo.isNotEmpty || (address.path.isNotEmpty && address.path != '/') ||
      address.hasQuery || address.hasFragment) {
    return null;
  }
  try {
    if (address.hasPort && (address.port < 1 || address.port > 65535)) return null;
    return address.hasPort ? address : address.replace(port: 5678);
  } on FormatException {
    return null;
  }
}

class PiApi {
  PiApi(this.base);
  final Uri base;
  final HttpClient _client = HttpClient()
    ..connectionTimeout = const Duration(seconds: 5);

  Uri uri(String path) => base.replace(path: path, query: null, fragment: null);

  Future<Uint8List> _request(String path,
      {Map<String, String>? body, String? token,
      Duration timeout = const Duration(seconds: 10)}) async {
    try {
      final request = body == null
          ? await _client.getUrl(uri(path)).timeout(timeout)
          : await _client.postUrl(uri(path)).timeout(timeout);
      if (token != null) request.headers.set('Authorization', 'Bearer $token');
      if (body != null) {
        request.headers.contentType = ContentType.json;
        request.write(jsonEncode(body));
      }
      final response = await request.close().timeout(timeout);
      final bytes = await response.fold<BytesBuilder>(
        BytesBuilder(),
        (builder, chunk) => builder..add(chunk),
      ).timeout(timeout);
      final data = bytes.takeBytes();
      if (response.statusCode < 200 || response.statusCode >= 300) {
        String message = 'Pi returned HTTP ${response.statusCode}.';
        try {
          final decoded = jsonDecode(utf8.decode(data));
          if (decoded is Map && decoded['detail'] is String) {
            message = decoded['detail'] as String;
          }
        } on FormatException {
          // Keep the HTTP status when the server does not return JSON.
        }
        throw ApiException(message);
      }
      return data;
    } on TimeoutException {
      throw ApiException('The Pi did not respond in time.');
    } on SocketException catch (error) {
      throw ApiException('Cannot connect to the Pi: ${error.message}');
    } on HttpException catch (error) {
      throw ApiException('Network error: ${error.message}');
    }
  }

  Future<Map<String, dynamic>> json(String path,
      {Map<String, String>? body, String? token, bool longRunning = false}) async {
    final bytes = await _request(path,
        body: body,
        token: token,
        timeout: Duration(seconds: longRunning ? 180 : 15));
    try {
      final value = jsonDecode(utf8.decode(bytes));
      if (value is! Map<String, dynamic>) {
        throw ApiException('The Pi returned an unexpected response.');
      }
      return value;
    } on FormatException {
      throw ApiException('The Pi returned invalid JSON.');
    }
  }

  Future<Uint8List> image(String path) => _request(path);

  void close() => _client.close(force: true);
}

enum Screen { main, setup, board, debug, robot }

String formatMm(Object? value) {
  if (value is List && value.length == 2 && value[0] is num && value[1] is num) {
    return '(${(value[0] as num).toStringAsFixed(1)}, ${(value[1] as num).toStringAsFixed(1)}) mm';
  }
  return 'n/a';
}

class Home extends StatefulWidget {
  const Home({super.key});

  @override
  State<Home> createState() => _HomeState();
}

class _HomeState extends State<Home> {
  PiApi api = PiApi(Uri.parse('http://raspberrypi.local:5678'));
  Screen screen = Screen.main;
  String player = 'r';
  String position = 'current';
  String difficulty = 'medium';
  String timeControl = '5';
  Map<String, dynamic> game = {'is_playing': false};
  Map<String, Uint8List> images = {};
  String? connectionError;
  bool polling = false;
  bool loadingImages = false;
  bool actionRunning = false;
  bool dialogOpen = false;
  String? announcedWinner;
  int connectionVersion = 0;
  int actionVersion = 0;
  String? controllerToken;
  Map<String, dynamic>? robotResult;
  bool robotBusy = false;
  String? robotError;
  Timer? timer;
  Timer? imageTimer;

  @override
  void initState() {
    super.initState();
    timer = Timer.periodic(
        const Duration(milliseconds: 100), (_) => refreshGame());
    imageTimer = Timer.periodic(const Duration(seconds: 1), (_) => refreshImages());
    refresh();
  }

  @override
  void dispose() {
    timer?.cancel();
    imageTimer?.cancel();
    api.close();
    super.dispose();
  }

  void refresh() {
    refreshGame();
    refreshImages();
  }

  Future<void> refreshGame() async {
    if (!polling) {
      polling = true;
      final version = connectionVersion;
      final currentAction = actionVersion;
      try {
        final data = await api.json('/api/xiangqi/game_snapshot',
            longRunning: true);
        if (mounted && version == connectionVersion &&
            currentAction == actionVersion) {
          setState(() {
            game = data;
            connectionError = null;
          });
          showGameNotice();
        }
      } catch (error) {
        if (mounted && version == connectionVersion) {
          setState(() => connectionError = error.toString());
        }
      } finally {
        polling = false;
      }
    }
  }

  Future<void> refreshImages() async {
    if (!mounted || loadingImages ||
        (screen != Screen.board && screen != Screen.debug)) return;
    loadingImages = true;
    final version = connectionVersion;
    final imageScreen = screen;
    final paths = screen == Screen.board
        ? ['/api/vision/visualization_frame']
        : [
            '/api/vision/original_snapshot',
            '/api/vision/debug_aligned_frame',
            '/api/vision/debug_markers_frame',
          ];
    try {
      final results = await Future.wait(paths.map(api.image));
      if (mounted && version == connectionVersion && screen == imageScreen) {
        setState(() {
          images = Map.fromIterables(paths, results);
        });
      }
    } catch (error) {
      if (mounted && version == connectionVersion) {
        setState(() => connectionError = error.toString());
      }
    } finally {
      loadingImages = false;
    }
  }

  // One manual measurement; the Pi runs YOLO on a raw camera frame only when asked.
  Future<void> measureRobot() async {
    if (robotBusy) return;
    final version = connectionVersion;
    setState(() {
      robotBusy = true;
      robotError = null;
    });
    try {
      final data = await api.json('/api/robot/live_positions', longRunning: true);
      if (mounted && version == connectionVersion) setState(() => robotResult = data);
    } catch (error) {
      if (mounted && version == connectionVersion) {
        setState(() => robotError = error.toString());
      }
    } finally {
      if (mounted) setState(() => robotBusy = false);
    }
  }

  Future<void> showMessage(String title, String message) async {
    if (!mounted || dialogOpen) return;
    dialogOpen = true;
    await showDialog<void>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(title),
        content: Text(message),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context),
            child: const Text('OK'),
          ),
        ],
      ),
    );
    dialogOpen = false;
  }

  Future<void> showGameNotice() async {
    if (dialogOpen || game['is_playing'] != true) return;
    final winner = game['winner'];
    if (winner is String && winner != announcedWinner) {
      announcedWinner = winner;
      final result = winner == game['player'] ? 'You win.' : 'COM wins.';
      await showMessage('Game over', game['finish_reason'] == 'timeout'
          ? '$result ${winner == game['player'] ? 'COM' : 'You'} ran out of time.'
          : result);
      return;
    }
  }

  Future<void> dismissWarning() => runAction(() async {
        final id = game['warning_id'];
        if (id is! String) throw ApiException('Warning has no identifier.');
        final result = await api.json('/api/xiangqi/dismiss_warning',
            body: {'warning_id': id});
        if (mounted) setState(() => game = result);
      });

  Future<void> runAction(Future<void> Function() action) async {
    if (actionRunning) return;
    actionVersion++;
    setState(() => actionRunning = true);
    try {
      await action();
    } catch (error) {
      await showMessage('Unable to continue', error.toString());
    } finally {
      if (mounted) setState(() => actionRunning = false);
    }
    if (mounted) refresh();
  }

  Future<void> startGame() => runAction(() async {
        final result = await api.json('/api/xiangqi/new_game',
            body: {
              'next_player': player,
              'position': position,
              'difficulty': difficulty,
              'time_control': timeControl,
              'mode': 'analyzer',
            },
            longRunning: true);
        if (!mounted) return;
        setState(() {
          game = result;
          announcedWinner = null;
          screen = Screen.board;
          images = {};
        });
      });

  Future<void> endTurn() => runAction(() async {
        final result = await api.json('/api/xiangqi/play',
            body: {}, longRunning: true);
        if (mounted) setState(() => game = result);
      });

  Future<void> hint() => runAction(() async {
        final result = await api.json('/api/xiangqi/get_hint',
            longRunning: true);
        if (mounted) {
          await showMessage('Hint',
              result['best_move'] == null ? 'No move returned.' : 'Move: ${result['best_move']}');
        }
      });

  Future<void> changeAddress() async {
    final controller = TextEditingController(text: api.base.toString());
    final input = await showDialog<String>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Raspberry Pi address'),
        content: TextField(
          controller: controller,
          keyboardType: TextInputType.url,
          decoration: const InputDecoration(
            labelText: 'Address',
            hintText: '192.168.1.10 or http://192.168.1.10:5678',
            helperText: 'The address can be saved while ChessAI is stopped.',
            helperMaxLines: 2,
          ),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context), child: const Text('Cancel')),
          TextButton(onPressed: () => Navigator.pop(context, controller.text.trim()),
              child: const Text('Connect')),
        ],
      ),
    );
    controller.dispose();
    if (input == null || !mounted) return;
    final address = parsePiAddress(input);
    if (address == null) {
      await showMessage('Invalid address', 'Enter an address such as 192.168.1.10 or http://192.168.1.10:5678.');
      return;
    }
    connectionVersion++;
    api.close();
    setState(() {
      api = PiApi(address);
      game = {'is_playing': false};
      images = {};
      connectionError = null;
      announcedWinner = null;
      controllerToken = null;
      screen = Screen.main;
    });
    refresh();
  }

  void navigate(Screen target) {
    setState(() {
      screen = target;
      images = {};
    });
    refresh();
  }

  Future<void> controlProgram() async {
    if (controllerToken == null) {
      final controller = TextEditingController();
      final token = await showDialog<String>(
        context: context,
        builder: (context) => AlertDialog(
          title: const Text('Controller token'),
          content: TextField(
            controller: controller,
            obscureText: true,
            autocorrect: false,
            enableSuggestions: false,
            decoration: const InputDecoration(labelText: 'Token from the Pi'),
          ),
          actions: [
            TextButton(onPressed: () => Navigator.pop(context), child: const Text('Cancel')),
            TextButton(onPressed: () => Navigator.pop(context, controller.text.trim()),
                child: const Text('Continue')),
          ],
        ),
      );
      controller.dispose();
      if (token == null || !mounted) return;
      if (token.isEmpty) {
        await showMessage('Token required', 'Enter the controller token from the Pi.');
        return;
      }
      controllerToken = token;
    }
    if (!mounted) return;
    final command = await showDialog<String>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('ChessAI program'),
        content: const Text('Stopping ChessAI ends the current game. The Pi stays powered on.'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, 'status'), child: const Text('Status')),
          TextButton(onPressed: () => Navigator.pop(context, 'start'), child: const Text('Start')),
          TextButton(onPressed: () => Navigator.pop(context, 'stop'), child: const Text('Stop')),
          TextButton(onPressed: () => Navigator.pop(context), child: const Text('Cancel')),
        ],
      ),
    );
    if (command == null || !mounted) return;
    if (command == 'stop') {
      final confirmed = await showDialog<bool>(
        context: context,
        builder: (context) => AlertDialog(
          title: const Text('Stop ChessAI?'),
          content: const Text('The current game and its move history will be lost.'),
          actions: [
            TextButton(onPressed: () => Navigator.pop(context, false), child: const Text('Cancel')),
            TextButton(onPressed: () => Navigator.pop(context, true), child: const Text('Stop')),
          ],
        ),
      );
      if (confirmed != true || !mounted) return;
    }
    await runAction(() async {
      final remote = PiApi(api.base.replace(port: 5679));
      try {
        final result = await remote.json('/$command',
            token: controllerToken, body: command == 'status' ? null : {},
            longRunning: true);
        if (mounted) {
          await showMessage('ChessAI program',
              result['running'] == true ? 'The program is running.' : 'The program is stopped.');
        }
      } on ApiException {
        controllerToken = null;
        rethrow;
      } finally {
        remote.close();
      }
    });
  }

  @override
  Widget build(BuildContext context) {
    final yourTurn = game['is_playing'] == true &&
        game['next_player'] == game['player'] && game['winner'] == null;
    return Scaffold(
      body: Stack(
        children: [
          const Positioned.fill(child: CustomPaint(painter: WoodPainter())),
          SafeArea(
            child: Column(
              children: [
                if (game['warning'] is String)
                  Material(
                    color: cream,
                    child: Padding(
                      padding: const EdgeInsets.all(6),
                      child: Row(children: [
                        Expanded(child: Text(game['warning'] as String,
                            style: const TextStyle(color: Colors.black))),
                        TextButton(onPressed: actionRunning ? null : dismissWarning,
                            child: const Text('Dismiss')),
                      ]),
                    ),
                  ),
                if (connectionError != null)
                  Material(
                    color: Colors.black87,
                    child: Padding(
                      padding: const EdgeInsets.all(6),
                      child: Text(
                        screen == Screen.main
                            ? 'ChessAI is not reachable: $connectionError\n'
                                'If it is stopped, use Start / Stop ChessAI.'
                            : connectionError!,
                        style: const TextStyle(color: Colors.white),
                      ),
                    ),
                  ),
                Expanded(
                  child: switch (screen) {
                    Screen.main => mainMenu(),
                    Screen.setup => setupMenu(),
                    Screen.board => boardPage(yourTurn),
                    Screen.debug => debugPage(),
                    Screen.robot => robotPage(),
                  },
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget mainMenu() => Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          children: [
            Align(
              alignment: Alignment.topRight,
              child: IconButton(
                tooltip: 'Pi address',
                onPressed: actionRunning ? null : changeAddress,
                icon: const Icon(Icons.settings, color: cream),
              ),
            ),
            const Expanded(
              child: Column(
                children: [
                  Expanded(child: Center(child: FittedBox(child: Text('XiangQi',
                      style: TextStyle(color: red, fontWeight: FontWeight.bold, fontSize: 100))))),
                  Expanded(child: Center(child: FittedBox(child: Text('GUI',
                      style: TextStyle(color: red, fontWeight: FontWeight.bold, fontSize: 100))))),
                ],
              ),
            ),
            ActionButton(label: 'Play', onPressed: () => navigate(Screen.setup)),
            const SizedBox(height: 12),
            ActionButton(label: 'Debug View', onPressed: () => navigate(Screen.debug)),
            const SizedBox(height: 12),
            ActionButton(label: 'Start / Stop ChessAI',
                onPressed: actionRunning ? null : controlProgram),
          ],
        ),
      );

  Widget setupMenu() => LayoutBuilder(builder: (context, constraints) {
        final unit = constraints.maxHeight / 13;
        return Padding(
          padding: const EdgeInsets.symmetric(horizontal: 12),
          child: Column(
            children: [
              SizedBox(height: unit, child: Row(children: [
                IconButton(onPressed: () => navigate(Screen.main),
                    icon: const Icon(Icons.arrow_back, color: cream)),
                const Expanded(child: Center(child: Text('New Game',
                    style: TextStyle(color: red, fontSize: 24, fontWeight: FontWeight.bold)))),
                const SizedBox(width: 48),
              ])),
              Expanded(child: optionGroup('Mode', [
                choice('Analyzer', true, () {}),
                choice('vs Robot', false, null),
              ])),
              Expanded(child: optionGroup('Your side', [
                choice('Red', player == 'r', () => setState(() => player = 'r')),
                choice('Black', player == 'b', () => setState(() => player = 'b')),
              ])),
              Expanded(child: optionGroup('Position', [
                choice('Starting Board', position == 'starting',
                    () => setState(() => position = 'starting')),
                choice('Current Board', position == 'current',
                    () => setState(() => position = 'current')),
              ])),
              Expanded(child: optionGroup('Difficulty', [
                choice('Easy', difficulty == 'easy', () => setState(() => difficulty = 'easy')),
                choice('Medium', difficulty == 'medium', () => setState(() => difficulty = 'medium')),
                choice('Hard', difficulty == 'hard', () => setState(() => difficulty = 'hard')),
                choice('Master', difficulty == 'expert', () => setState(() => difficulty = 'expert')),
              ])),
              Expanded(child: optionGroup('Timer', [
                choice('5 min', timeControl == '5', () => setState(() => timeControl = '5')),
                choice('5 + 5', timeControl == '5+5', () => setState(() => timeControl = '5+5')),
                choice('10 min', timeControl == '10', () => setState(() => timeControl = '10')),
                choice('10 + 5', timeControl == '10+5', () => setState(() => timeControl = '10+5')),
              ])),
              SizedBox(
                height: math.max(45.0, unit * 1.3),
                child: ActionButton(label: actionRunning ? 'Starting...' : 'Start',
                    onPressed: actionRunning ? null : startGame),
              ),
              const SizedBox(height: 8),
            ],
          ),
        );
      });

  Widget optionGroup(String title, List<Widget> choices) =>
      LayoutBuilder(builder: (context, constraints) {
        final buttonHeight = math.min(44.0, constraints.maxHeight * .6);
        return Column(
          children: [
            Expanded(child: Center(child: FittedBox(child: Text(title,
                style: const TextStyle(color: red, fontWeight: FontWeight.bold, fontSize: 21))))),
            SizedBox(height: buttonHeight, child: Row(
                children: choices.map((widget) => Expanded(child: widget)).toList())),
          ],
        );
      });

  Widget choice(String label, bool selected, VoidCallback? onPressed) => Padding(
        padding: const EdgeInsets.symmetric(horizontal: 2),
        child: OutlinedButton(
          onPressed: onPressed,
          style: OutlinedButton.styleFrom(
            padding: const EdgeInsets.symmetric(horizontal: 2),
            backgroundColor: selected ? red : cream,
            foregroundColor: Colors.black,
            disabledBackgroundColor: Colors.grey,
            disabledForegroundColor: Colors.black54,
            side: const BorderSide(color: Colors.black, width: 2),
          ),
          child: FittedBox(child: Text(label, maxLines: 1,
              style: const TextStyle(fontWeight: FontWeight.bold))),
        ),
      );

  String clockFor(String? side) {
    final clock = game['clock'];
    if (clock is! Map || clock['remaining'] is! Map) return '--:--';
    final seconds = (clock['remaining'] as Map)[side];
    if (seconds is! num) return '--:--';
    final total = math.max(0, seconds.ceil());
    return '${total ~/ 60}:${(total % 60).toString().padLeft(2, '0')}';
  }

  Widget boardPage(bool yourTurn) => LayoutBuilder(builder: (context, constraints) {
        final boardWidth = math.min(constraints.maxWidth, constraints.maxHeight * .54);
        final square = boardWidth / 8;
        return Column(
          children: [
            SizedBox(
              height: 52,
              child: Stack(alignment: Alignment.center, children: [
                Padding(
                  padding: const EdgeInsets.symmetric(horizontal: 48),
                  child: FittedBox(child: Text(game['winner'] != null ? 'GAME OVER' :
                    'YOU ${clockFor(game['player'] as String?)} ${yourTurn ? "●" : ""} | COM ${clockFor(game['player'] == 'r' ? 'b' : 'r')} ${!yourTurn ? "●" : ""}',
                    style: const TextStyle(color: red, fontWeight: FontWeight.bold, fontSize: 22))),
                ),
                Align(alignment: Alignment.centerRight, child: boardMenu()),
              ]),
            ),
            const Spacer(),
            SizedBox(width: boardWidth, height: boardWidth * 1.12,
                child: imageBox('/api/vision/visualization_frame', 'Waiting for board')),
            const SizedBox(height: 8),
            SizedBox(
              width: square * 6,
              height: square * 2,
              child: ActionButton(label: actionRunning ? 'Analyzing...' : 'END TURN',
                  onPressed: yourTurn && !actionRunning && game['busy'] != true ? endTurn : null),
            ),
            const Spacer(flex: 2),
            SizedBox(
              width: double.infinity,
              height: square,
              child: ActionButton(label: 'NEW GAME',
                  onPressed: actionRunning ? null : () => navigate(Screen.setup)),
            ),
          ],
        );
      });

  Widget boardMenu() => PopupMenuButton<String>(
        tooltip: 'Menu',
        icon: const Icon(Icons.menu, color: cream),
        onSelected: (value) {
          if (value == 'main') navigate(Screen.main);
          if (value == 'debug') navigate(Screen.debug);
          if (value == 'history') showHistory();
          if (value == 'hint') hint();
        },
        itemBuilder: (context) => [
          const PopupMenuItem(value: 'main', child: Text('Main Menu')),
          const PopupMenuItem(value: 'debug', child: Text('Debug View')),
          const PopupMenuItem(value: 'history', child: Text('Move List')),
          PopupMenuItem(value: 'hint', enabled: !actionRunning &&
              game['next_player'] == game['player'] && game['winner'] == null,
              child: const Text('Hint')),
        ],
      );

  Future<void> showHistory() async {
    final moves = game['moves'];
    final list = moves is List ? moves : [];
    await showDialog<void>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Move List'),
        content: SizedBox(
          width: double.maxFinite,
          child: list.isEmpty ? const Text('No moves yet.') : ListView.builder(
            shrinkWrap: true,
            itemCount: list.length,
            itemBuilder: (context, index) {
              final number = list.length - index;
              return Text('$number. ${list[number - 1]}');
            },
          ),
        ),
        actions: [TextButton(onPressed: () => Navigator.pop(context), child: const Text('Close'))],
      ),
    );
  }

  Widget debugPage() => Column(
        children: [
          SizedBox(height: 52, child: Row(children: [
            PopupMenuButton<String>(
              tooltip: 'Menu',
              icon: const Icon(Icons.menu, color: cream),
              onSelected: (value) => navigate(switch (value) {
                'play' => Screen.setup,
                'robot' => Screen.robot,
                _ => Screen.main,
              }),
              itemBuilder: (context) => [
                const PopupMenuItem(value: 'play', child: Text('Play')),
                const PopupMenuItem(value: 'robot', child: Text('Robot Positions')),
                const PopupMenuItem(value: 'main', child: Text('Main Menu')),
              ],
            ),
            const Expanded(child: Text('Debug View', textAlign: TextAlign.center,
                style: TextStyle(color: red, fontWeight: FontWeight.bold, fontSize: 24))),
            const SizedBox(width: 48),
          ])),
          Expanded(child: debugImage('Camera', '/api/vision/original_snapshot')),
          Expanded(child: debugImage('Aligned board / detections', '/api/vision/debug_aligned_frame')),
          Expanded(child: debugImage('Camera / markers', '/api/vision/debug_markers_frame')),
        ],
      );

  Widget robotPage() {
    final result = robotResult;
    final plane = result?['plane'] as Map<String, dynamic>?;
    final marker = result?['robot_marker'] as Map<String, dynamic>?;
    final gripper = result?['gripper'] as Map<String, dynamic>?;
    final pieces = (result?['pieces'] as List?) ?? const [];
    final warnings = (result?['warnings'] as List?) ?? const [];
    const style = TextStyle(color: cream);
    return Column(
      children: [
        SizedBox(height: 52, child: Row(children: [
          IconButton(
            tooltip: 'Back',
            icon: const Icon(Icons.arrow_back, color: cream),
            onPressed: () => navigate(Screen.debug),
          ),
          const Expanded(child: Text('Robot Positions', textAlign: TextAlign.center,
              style: TextStyle(color: red, fontWeight: FontWeight.bold, fontSize: 24))),
          const SizedBox(width: 48),
        ])),
        Padding(
          padding: const EdgeInsets.all(8),
          child: ActionButton(
              label: robotBusy ? 'Measuring...' : 'Measure now',
              onPressed: robotBusy ? null : measureRobot),
        ),
        if (robotError != null)
          Padding(padding: const EdgeInsets.all(8),
              child: Text(robotError!, style: const TextStyle(color: Colors.white))),
        Expanded(
          child: result == null
              ? const Center(child: Text('Tap Measure now. Positions come from the raw camera view, '
                  'not the aligned board.', textAlign: TextAlign.center, style: style))
              : ListView(padding: const EdgeInsets.all(8), children: [
                  if (result['calibrated'] != true)
                    const Text('Not calibrated: robot coordinates unavailable.', style: style),
                  if (plane != null)
                    Text('Plane fit error ${(plane['rms_mm'] as num).toStringAsFixed(2)} mm, '
                        'marker side ${(plane['mean_marker_side_mm'] as num).toStringAsFixed(2)} mm',
                        style: style),
                  Text(marker == null
                      ? 'Robot marker not visible'
                      : 'Robot marker: board ${formatMm(marker['board_mm'])}, '
                          'robot ${formatMm(marker['robot_mm'])}',
                      style: style),
                  if (gripper != null)
                    Text('Gripper: robot ${formatMm(gripper['robot_mm'])}, '
                        'from base ${gripper['distance_from_base_mm']} mm', style: style),
                  for (final warning in warnings) Text('Warning: $warning', style: style),
                  const Divider(color: cream),
                  Text('${pieces.length} pieces', style: style),
                  for (final piece in pieces)
                    if (piece is Map<String, dynamic>)
                      Text('${piece['label']}  board ${formatMm(piece['board_mm'])}  '
                          'robot ${formatMm(piece['robot_mm'])}'
                          '${piece['reachable'] == false ? '  (out of reach)' : ''}',
                          style: style),
                ]),
        ),
      ],
    );
  }

  Widget debugImage(String label, String path) => Column(
        children: [
          Text(label, style: const TextStyle(color: cream, fontWeight: FontWeight.bold)),
          Expanded(child: imageBox(path, 'Waiting for $label')),
        ],
      );

  Widget imageBox(String path, String placeholder) {
    final bytes = images[path];
    return bytes == null
        ? Center(child: Text(placeholder, style: const TextStyle(color: cream)))
        : Image.memory(bytes, fit: BoxFit.contain, gaplessPlayback: true,
            errorBuilder: (_, __, ___) => Center(child: Text('Invalid image: $path')));
  }
}

class ActionButton extends StatelessWidget {
  const ActionButton({super.key, required this.label, required this.onPressed});
  final String label;
  final VoidCallback? onPressed;

  @override
  Widget build(BuildContext context) => SizedBox(
        width: double.infinity,
        height: 58,
        child: OutlinedButton(
          onPressed: onPressed,
          style: OutlinedButton.styleFrom(
            backgroundColor: cream,
            foregroundColor: Colors.black,
            disabledBackgroundColor: Colors.grey,
            disabledForegroundColor: Colors.black54,
            side: const BorderSide(color: Colors.black, width: 2),
            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(8)),
          ),
          child: FittedBox(child: Text(label,
              style: const TextStyle(fontSize: 24, fontWeight: FontWeight.bold))),
        ),
      );
}

class WoodPainter extends CustomPainter {
  const WoodPainter();

  @override
  void paint(Canvas canvas, Size size) {
    canvas.drawRect(Offset.zero & size, Paint()..color = const Color(0xff563320));
    final paint = Paint()
      ..strokeWidth = 1
      ..style = PaintingStyle.stroke;
    for (var x = 0; x < size.width; x += 3) {
      final alpha = 15 + ((x * 37) % 35);
      paint.color = Color.fromARGB(alpha, 15, 5, 0);
      final path = Path()..moveTo(x.toDouble(), 0);
      for (var y = 0; y <= size.height; y += 12) {
        path.lineTo(x.toDouble() + math.sin(y / 85 + x / 25) * 3, y.toDouble());
      }
      canvas.drawPath(path, paint);
    }
  }

  @override
  bool shouldRepaint(covariant WoodPainter oldDelegate) => false;
}
