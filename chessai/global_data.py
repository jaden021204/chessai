from threading import Condition, Lock

environment = "local" # local or extension
data_root = None

working_camera_ports = []
camera_id = 1
camera_thread = None
camera_is_running = False
camera_shutdown_signal = False
frame_lock = Lock()
# Notified (while holding frame_lock) each time capture_loop() stores a new frame.
frame_condition = Condition(frame_lock)
frame_sequence = 0
original_frame = None
capture_profile = None
debug_frame = None
debug_aligned_frame = None
debug_markers_frame = None
visualization_frame = None
visualization_jpeg = None
# time.monotonic() of the last debug image request, or None if never requested.
last_debug_request = None

board_lock = Lock()
board_array = None
board_capture_profile = None

game_lock = Lock()
game_state = None
prev_game_state = None

chess_engine = None
