use autopilot_qa_smoke::payload_length;

#[test]
fn shared_hello_frame_has_the_declared_payload_length() {
    let frame: Vec<u8> = include_str!("../../tests/fixtures/ipc_hello_v1.hex")
        .split_ascii_whitespace()
        .map(|byte| u8::from_str_radix(byte, 16).expect("fixture contains hex bytes"))
        .collect();
    let (header, payload) = frame
        .split_first_chunk::<4>()
        .expect("fixture has a header");

    assert!(!payload.is_empty());
    assert_eq!(payload_length(*header) as usize, payload.len());
}
