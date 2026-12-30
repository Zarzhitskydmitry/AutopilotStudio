//! Native smoke harness for the shared IPC fixture.

#![forbid(unsafe_code)]

/// Interpret the four-byte big-endian size in an IPC frame.
pub fn payload_length(header: [u8; 4]) -> u32 {
    u32::from_be_bytes(header)
}
