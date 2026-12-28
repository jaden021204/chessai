#include <Arduino.h>
#include <Servo.h>

// ================= CNC SHIELD V3 PINS =================
const byte J1_STEP_PIN = 2;
const byte J2_STEP_PIN = 3;
const byte Z_STEP_PIN  = 4;
const byte J1_DIR_PIN  = 5;
const byte J2_DIR_PIN  = 6;
const byte Z_DIR_PIN   = 7;
const byte ENABLE_PIN  = 8; // Active LOW

const byte J1_LIMIT_PIN = 9;  // X Limit
const byte J2_LIMIT_PIN = 10; // Y Limit
const byte Z_LIMIT_PIN  = 11; // Z Limit

const byte SERVO_PIN = A0; // MG995 Gripper Servo

// ================= SERVO & LIMIT CONFIGURATION =================
Servo myservo;
int pos = 0; // Current servo angle tracking

// NC (Normally Closed) Switches: Reading LOW = Pressed when wired to GND with PULLUP
const bool LIMIT_ACTIVE_LOW = false; 

// Target position tracking
long currentJ1Steps = 0;
long currentJ2Steps = 0;
long currentZSteps  = 0;

// Helper function to check limit switch state
bool limitPressed(byte pin) {
  int v = digitalRead(pin);
  return LIMIT_ACTIVE_LOW ? (v == LOW) : (v == HIGH);
}

void setEnable(bool on) {
  digitalWrite(ENABLE_PIN, on ? LOW : HIGH); // Active LOW enable
}

void pulseStep(byte stepPin) {
  digitalWrite(stepPin, HIGH);
  delayMicroseconds(700);
  digitalWrite(stepPin, LOW);
  delayMicroseconds(700);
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

// ================= HOMING ROUTINES (RELEASE THEN SEEK) =================
bool homeJoint(byte stepPin, byte dirPin, byte limitPin, const char* name) {
  const long RELEASE_MAX = 500;
  const long SEEK_MAX = 7000;

  // Phase 1: If switch is ALREADY pressed, release it by backing off (+100 steps)
  if (limitPressed(limitPin)) {
    long released = 0;
    while (limitPressed(limitPin) && released < RELEASE_MAX) {
      moveRawSteps(stepPin, dirPin, 100);
      released += 100;
      delay(5);
    }
    if (limitPressed(limitPin)) {
      Serial.print(F("ERR HOME ")); Serial.print(name); Serial.println(F(" release timeout"));
      return false;
    }
  }

  // Phase 2: Seek limit switch (-10 steps at a time)
  long sought = 0;
  while (!limitPressed(limitPin) && sought < SEEK_MAX) {
    moveRawSteps(stepPin, dirPin, -10);
    sought += 10;
    delay(5);
  }

  if (!limitPressed(limitPin)) {
    Serial.print(F("ERR HOME ")); Serial.print(name); Serial.println(F(" seek timeout"));
    return false;
  }
  
  return true;
}

void homeAllAxes() {
  setEnable(true);
  Serial.println(F("Homing Z..."));
  if (homeJoint(Z_STEP_PIN, Z_DIR_PIN, Z_LIMIT_PIN, "Z")) currentZSteps = 0;

  Serial.println(F("Homing J1..."));
  if (homeJoint(J1_STEP_PIN, J1_DIR_PIN, J1_LIMIT_PIN, "J1")) currentJ1Steps = 0;

  Serial.println(F("Homing J2..."));
  if (homeJoint(J2_STEP_PIN, J2_DIR_PIN, J2_LIMIT_PIN, "J2")) currentJ2Steps = 0;

  setEnable(false);
  Serial.println(F("Homing Complete"));
}


void setup() {
  Serial.begin(115200);

  pinMode(J1_STEP_PIN, OUTPUT); pinMode(J1_DIR_PIN, OUTPUT);
  pinMode(J2_STEP_PIN, OUTPUT); pinMode(J2_DIR_PIN, OUTPUT);
  pinMode(Z_STEP_PIN, OUTPUT);  pinMode(Z_DIR_PIN, OUTPUT);
  pinMode(ENABLE_PIN, OUTPUT);

  pinMode(J1_LIMIT_PIN, INPUT_PULLUP);
  pinMode(J2_LIMIT_PIN, INPUT_PULLUP);
  pinMode(Z_LIMIT_PIN, INPUT_PULLUP);

  setEnable(false); // Drivers OFF on startup

  // Attach servo to pin A0
  myservo.attach(SERVO_PIN);
  myservo.write(0); // Default starting position
  pos = 0;

  Serial.println(F("SCARA_ROBOT_READY"));
}

void loop() {
  if (Serial.available() > 0) {
    String cmd = Serial.readStringUntil('\n');
    cmd.trim();
    cmd.toUpperCase();

    if (cmd == "E1") {
      setEnable(true);
      Serial.println(F("ok ENABLE"));
    } 
    else if (cmd == "E0") {
      setEnable(false);
      Serial.println(F("ok DISABLE"));
    } 
    else if (cmd == "$H" || cmd == "HOME") {
      homeAllAxes();
      Serial.println(F("ok"));
    } 
    // Sweep servo from 0 to 180 degrees
    else if (cmd == "OPEN") {
      for (pos = 0; pos <= 180; pos += 1) {
        myservo.write(pos);
        delay(15);
      }
      Serial.println(F("ok OPEN"));
    }
    // Sweep servo from 180 to 0 degrees
    else if (cmd == "CLOSE") {
      for (pos = 180; pos >= 0; pos -= 1) {
        myservo.write(pos);
        delay(15);
      }
      Serial.println(F("ok CLOSE"));
    }
    else if (cmd.startsWith("MOVE")) {
      long targetJ1 = 0, targetJ2 = 0, targetZ = 0;
      // Parse: MOVE <target_j1_steps> <target_j2_steps> <target_z_steps>
      sscanf(cmd.c_str(), "MOVE %ld %ld %ld", &targetJ1, &targetJ2, &targetZ);
      // Enable Drivers & Move Steppers
      setEnable(true);
      long diffJ1 = targetJ1 - currentJ1Steps;
      long diffJ2 = targetJ2 - currentJ2Steps;
      long diffZ  = targetZ - currentZSteps;
      moveRawSteps(Z_STEP_PIN, Z_DIR_PIN, diffZ);
      moveRawSteps(J1_STEP_PIN, J1_DIR_PIN, diffJ1);
      moveRawSteps(J2_STEP_PIN, J2_DIR_PIN, diffJ2);
      currentJ1Steps = targetJ1;
      currentJ2Steps = targetJ2;
      currentZSteps  = targetZ;

      setEnable(false); // Turn off motor current after movement

      Serial.println(F("ok"));

    }

  }

}
