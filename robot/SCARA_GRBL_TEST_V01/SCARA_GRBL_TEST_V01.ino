// =============================================================================
// SCARA XiangQi robot firmware (Arduino Uno + CNC Shield V3)
//
// Runs entirely from flash: after any power-up or reset it starts in a known
// state (drivers off, servo at SERVO_START_ANGLE, "not homed") and waits for
// text commands over USB serial. Nothing needs re-flashing between matches;
// the Raspberry Pi starts each match with SESSION (or HOME).
//
// Commands (one per line, case-insensitive, 115200 baud). Every command ends
// with exactly one reply line that starts with "ok" or "ERR". Other lines
// (e.g. "Homing Z...") are progress messages and may come before it.
//   PING                    -> ok PONG <firmware version>
//   STATUS                  -> ok STATUS homed=<0|1> j1=.. j2=.. z=.. servo=..
//   HOME  (or $H)           -> home Z, J1, J2; tracked steps become 0
//   SESSION                 -> match start: home all axes, reset tracked state
//   ZERO                    -> treat the CURRENT pose as home (no motion)
//   E1 / E0                 -> motor drivers on / off
//   OPEN / CLOSE            -> slow servo sweep (see SERVO_* settings)
//   MOVE <j1> <j2> <z>      -> absolute target in steps
// =============================================================================
#include <Arduino.h>
#include <Servo.h>
#include <stdlib.h>
#include <string.h>
#include <ctype.h>

#define FIRMWARE_VERSION "SCARA_V02"  // Python checks this after connecting

// ================= CNC SHIELD V3 PINS (do not change for this hardware) =====
const byte J1_STEP_PIN = 2;
const byte J2_STEP_PIN = 3;
const byte Z_STEP_PIN  = 4;
const byte J1_DIR_PIN  = 5;
const byte J2_DIR_PIN  = 6;
const byte Z_DIR_PIN   = 7;
const byte ENABLE_PIN  = 8;   // Active LOW

const byte J1_LIMIT_PIN = 9;  // X limit
const byte J2_LIMIT_PIN = 10; // Y limit
const byte Z_LIMIT_PIN  = 11; // Z limit

const byte SERVO_PIN = A0;    // MG995 gripper servo

// ================= TUNABLE SETTINGS =========================================
const long SERIAL_BAUD = 115200;

// Limit switches use INPUT_PULLUP. With LIMIT_ACTIVE_LOW = false a switch counts
// as "pressed" when the pin reads HIGH (normally-closed switch that opens).
const bool LIMIT_ACTIVE_LOW = false;

// Stepper pulse timing. Raising these slows every move; also raise the matching
// timeouts in robot_controller.py (MOVE_TIMEOUT_S / HOME_TIMEOUT_S).
const unsigned int STEP_HIGH_US = 700;
const unsigned int STEP_LOW_US  = 700;

// Homing (release first if the switch is already pressed, then seek it).
const long HOME_RELEASE_MAX_STEPS   = 500;  // give up releasing after this many
const long HOME_RELEASE_CHUNK_STEPS = 100;  // back off (+) this many per try
const long HOME_RELEASE_DELAY_MS    = 5;
const long HOME_SEEK_MAX_STEPS      = 7000; // give up seeking after this many
const long HOME_SEEK_CHUNK_STEPS    = 10;   // move (-) this many per check
const long HOME_SEEK_DELAY_MS       = 5;

// Servo sweeps. OPEN sweeps toward SERVO_OPEN_ANGLE (0 -> 180 originally) and
// CLOSE toward SERVO_CLOSE_ANGLE (180 -> 0). Each sweep starts from wherever
// the servo currently is.
const int SERVO_START_ANGLE    = 0;   // angle applied at power-up
const int SERVO_OPEN_ANGLE     = 180;
const int SERVO_CLOSE_ANGLE    = 0;
const int SERVO_STEP_DEGREES   = 1;
const int SERVO_STEP_DELAY_MS  = 15;

// Safety behaviour.
// true  = MOVE is refused until HOME / SESSION / ZERO has established where
//         the arm is. Set false only to restore the old "move immediately" mode.
const bool REQUIRE_HOMED_FOR_MOVE = true;
// true = switch the drivers off after each MOVE (original behaviour).
const bool DISABLE_MOTORS_AFTER_MOVE = true;

// Sanity bounds for MOVE targets (steps, tracked from home = 0). They exist to
// reject garbage/typos, not to describe the exact mechanical range; tune them.
const long J1_MIN_STEPS = -3200, J1_MAX_STEPS = 3200;
const long J2_MIN_STEPS = -3200, J2_MAX_STEPS = 3200;
const long Z_MIN_STEPS  = 0,     Z_MAX_STEPS  = 7000;

const byte RX_BUFFER_SIZE = 64;

// ================= STATE =====================================================
Servo gripper;
int servoAngle = SERVO_START_ANGLE;

long currentJ1Steps = 0;
long currentJ2Steps = 0;
long currentZSteps  = 0;
bool homed = false;  // false after power-up/reset until HOME/SESSION/ZERO

char rxBuffer[RX_BUFFER_SIZE];
byte rxLength = 0;
bool rxOverflow = false;

// ================= LOW-LEVEL HELPERS ========================================
bool limitPressed(byte pin) {
  int v = digitalRead(pin);
  return LIMIT_ACTIVE_LOW ? (v == LOW) : (v == HIGH);
}

void setEnable(bool on) {
  digitalWrite(ENABLE_PIN, on ? LOW : HIGH);  // active LOW
}

void pulseStep(byte stepPin) {
  digitalWrite(stepPin, HIGH);
  delayMicroseconds(STEP_HIGH_US);
  digitalWrite(stepPin, LOW);
  delayMicroseconds(STEP_LOW_US);
}

void moveRawSteps(byte stepPin, byte dirPin, long steps, bool reverseDir = false) {
  if (steps == 0) return;
  bool dir = steps > 0 ? HIGH : LOW;
  if (reverseDir) dir = !dir;
  digitalWrite(dirPin, dir);

  long count = labs(steps);
  for (long i = 0; i < count; i++) {
    pulseStep(stepPin);
  }
}

void sweepServoTo(int target) {
  while (servoAngle != target) {
    int remaining = target - servoAngle;
    int step = min(abs(remaining), SERVO_STEP_DEGREES);
    servoAngle += (remaining > 0) ? step : -step;
    gripper.write(servoAngle);
    delay(SERVO_STEP_DELAY_MS);
  }
}

// ================= HOMING (RELEASE THEN SEEK) ===============================
// Returns true on success. On failure it prints one "ERR HOME ..." line.
bool homeJoint(byte stepPin, byte dirPin, byte limitPin, const char* name) {
  // Phase 1: switch already pressed -> back off (+) until it releases.
  if (limitPressed(limitPin)) {
    long released = 0;
    while (limitPressed(limitPin) && released < HOME_RELEASE_MAX_STEPS) {
      moveRawSteps(stepPin, dirPin, HOME_RELEASE_CHUNK_STEPS);
      released += HOME_RELEASE_CHUNK_STEPS;
      delay(HOME_RELEASE_DELAY_MS);
    }
    if (limitPressed(limitPin)) {
      Serial.print(F("ERR HOME ")); Serial.print(name); Serial.println(F(" release timeout"));
      return false;
    }
  }

  // Phase 2: seek the switch in the negative direction.
  long sought = 0;
  while (!limitPressed(limitPin) && sought < HOME_SEEK_MAX_STEPS) {
    moveRawSteps(stepPin, dirPin, -HOME_SEEK_CHUNK_STEPS);
    sought += HOME_SEEK_CHUNK_STEPS;
    delay(HOME_SEEK_DELAY_MS);
  }

  if (!limitPressed(limitPin)) {
    Serial.print(F("ERR HOME ")); Serial.print(name); Serial.println(F(" seek timeout"));
    return false;
  }
  return true;
}

// Homes Z, then J1, then J2. Stops at the first failure (arm left "not homed").
bool homeAllAxes() {
  homed = false;
  setEnable(true);

  Serial.println(F("Homing Z..."));
  if (!homeJoint(Z_STEP_PIN, Z_DIR_PIN, Z_LIMIT_PIN, "Z")) { setEnable(false); return false; }
  currentZSteps = 0;

  Serial.println(F("Homing J1..."));
  if (!homeJoint(J1_STEP_PIN, J1_DIR_PIN, J1_LIMIT_PIN, "J1")) { setEnable(false); return false; }
  currentJ1Steps = 0;

  Serial.println(F("Homing J2..."));
  if (!homeJoint(J2_STEP_PIN, J2_DIR_PIN, J2_LIMIT_PIN, "J2")) { setEnable(false); return false; }
  currentJ2Steps = 0;

  setEnable(false);
  homed = true;
  Serial.println(F("Homing Complete"));
  return true;
}

// ================= COMMAND HANDLERS =========================================
// Parses "<j1> <j2> <z>" (three signed integers, nothing else).
bool parseThreeLongs(const char* text, long out[3]) {
  char* end = (char*)text;
  for (byte i = 0; i < 3; i++) {
    const char* start = end;
    out[i] = strtol(start, &end, 10);
    if (end == start) return false;
  }
  while (*end == ' ') end++;
  return *end == '\0';
}

void handleMove(const char* args) {
  long target[3];
  if (!parseThreeLongs(args, target)) {
    Serial.println(F("ERR MOVE usage: MOVE <j1> <j2> <z>"));
    return;
  }
  if (REQUIRE_HOMED_FOR_MOVE && !homed) {
    Serial.println(F("ERR MOVE not homed (send HOME or SESSION first)"));
    return;
  }
  if (target[0] < J1_MIN_STEPS || target[0] > J1_MAX_STEPS ||
      target[1] < J2_MIN_STEPS || target[1] > J2_MAX_STEPS ||
      target[2] < Z_MIN_STEPS  || target[2] > Z_MAX_STEPS) {
    Serial.println(F("ERR MOVE target outside limits"));
    return;
  }

  setEnable(true);
  // Same order as before: Z, then J1, then J2.
  moveRawSteps(Z_STEP_PIN,  Z_DIR_PIN,  target[2] - currentZSteps);
  moveRawSteps(J1_STEP_PIN, J1_DIR_PIN, target[0] - currentJ1Steps);
  moveRawSteps(J2_STEP_PIN, J2_DIR_PIN, target[1] - currentJ2Steps);
  currentJ1Steps = target[0];
  currentJ2Steps = target[1];
  currentZSteps  = target[2];
  if (DISABLE_MOTORS_AFTER_MOVE) setEnable(false);

  Serial.println(F("ok"));
}

void printStatus() {
  Serial.print(F("ok STATUS homed=")); Serial.print(homed ? 1 : 0);
  Serial.print(F(" j1=")); Serial.print(currentJ1Steps);
  Serial.print(F(" j2=")); Serial.print(currentJ2Steps);
  Serial.print(F(" z="));  Serial.print(currentZSteps);
  Serial.print(F(" servo=")); Serial.println(servoAngle);
}

// `cmd` is already upper-case and trimmed.
void handleCommand(char* cmd) {
  if (strcmp(cmd, "PING") == 0) {
    Serial.println(F("ok PONG " FIRMWARE_VERSION));
  }
  else if (strcmp(cmd, "STATUS") == 0) {
    printStatus();
  }
  else if (strcmp(cmd, "E1") == 0) {
    setEnable(true);
    Serial.println(F("ok ENABLE"));
  }
  else if (strcmp(cmd, "E0") == 0) {
    setEnable(false);
    Serial.println(F("ok DISABLE"));
  }
  else if (strcmp(cmd, "$H") == 0 || strcmp(cmd, "HOME") == 0) {
    if (homeAllAxes()) Serial.println(F("ok"));
  }
  else if (strcmp(cmd, "SESSION") == 0) {
    // Match start: known-good state regardless of what happened before.
    if (homeAllAxes()) Serial.println(F("ok SESSION"));
  }
  else if (strcmp(cmd, "ZERO") == 0) {
    currentJ1Steps = currentJ2Steps = currentZSteps = 0;
    homed = true;
    Serial.println(F("ok ZERO"));
  }
  else if (strcmp(cmd, "OPEN") == 0) {
    sweepServoTo(SERVO_OPEN_ANGLE);
    Serial.println(F("ok OPEN"));
  }
  else if (strcmp(cmd, "CLOSE") == 0) {
    sweepServoTo(SERVO_CLOSE_ANGLE);
    Serial.println(F("ok CLOSE"));
  }
  else if (strncmp(cmd, "MOVE", 4) == 0 && (cmd[4] == ' ' || cmd[4] == '\0')) {
    handleMove(cmd + 4);
  }
  else {
    Serial.print(F("ERR UNKNOWN ")); Serial.println(cmd);
  }
}

// Reads bytes without blocking and runs one command per complete line.
void pollSerial() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      rxBuffer[rxLength] = '\0';
      if (rxOverflow) {
        Serial.println(F("ERR LINE TOO LONG"));
      } else if (rxLength > 0) {
        handleCommand(rxBuffer);
      }
      rxLength = 0;
      rxOverflow = false;
    } else if (rxLength < RX_BUFFER_SIZE - 1) {
      rxBuffer[rxLength++] = (char)toupper(c);
    } else {
      rxOverflow = true;
    }
  }
}

// ================= ARDUINO ENTRY POINTS =====================================
void setup() {
  Serial.begin(SERIAL_BAUD);

  pinMode(J1_STEP_PIN, OUTPUT); pinMode(J1_DIR_PIN, OUTPUT);
  pinMode(J2_STEP_PIN, OUTPUT); pinMode(J2_DIR_PIN, OUTPUT);
  pinMode(Z_STEP_PIN, OUTPUT);  pinMode(Z_DIR_PIN, OUTPUT);
  pinMode(ENABLE_PIN, OUTPUT);

  pinMode(J1_LIMIT_PIN, INPUT_PULLUP);
  pinMode(J2_LIMIT_PIN, INPUT_PULLUP);
  pinMode(Z_LIMIT_PIN, INPUT_PULLUP);

  setEnable(false);  // drivers off at power-up

  gripper.attach(SERVO_PIN);
  servoAngle = SERVO_START_ANGLE;
  gripper.write(servoAngle);

  Serial.println(F("SCARA_ROBOT_READY"));
}

void loop() {
  pollSerial();
}
