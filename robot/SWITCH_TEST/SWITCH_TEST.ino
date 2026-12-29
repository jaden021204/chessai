// Temporary diagnostic: prints the raw limit switch levels. No motor or servo moves.
// Upload the SCARA_GRBL_TEST_V01 firmware again when you are done.

const byte LIMIT_PINS[3] = {9, 10, 11};  // J1, J2, Z
const char* NAMES[3] = {"J1", "J2", "Z"};
const byte ENABLE_PIN = 8;               // Active LOW

int last[3] = {-1, -1, -1};
unsigned long changes[3] = {0, 0, 0};
unsigned long lastPrint = 0;

void setup() {
  pinMode(ENABLE_PIN, OUTPUT);
  digitalWrite(ENABLE_PIN, HIGH);  // motors off, so the arm can be moved by hand
  for (byte i = 0; i < 3; i++) pinMode(LIMIT_PINS[i], INPUT_PULLUP);
  Serial.begin(115200);
}

void loop() {
  bool changed = false;
  for (byte i = 0; i < 3; i++) {
    int now = digitalRead(LIMIT_PINS[i]);
    if (now != last[i]) {
      if (last[i] != -1) changes[i]++;
      last[i] = now;
      changed = true;
    }
  }
  if (changed || millis() - lastPrint >= 1000) {
    lastPrint = millis();
    for (byte i = 0; i < 3; i++) {
      Serial.print(NAMES[i]);
      // Same rule as the robot firmware (LIMIT_ACTIVE_LOW = false): HIGH means pressed.
      Serial.print(last[i] == HIGH ? F("=PRESSED(HIGH)") : F("=released(LOW)"));
      Serial.print(F(" changes="));
      Serial.print(changes[i]);
      Serial.print(F("   "));
    }
    Serial.println();
    delay(20);
  }
}
