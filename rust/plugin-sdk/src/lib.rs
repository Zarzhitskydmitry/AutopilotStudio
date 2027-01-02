//! C ABI helpers for isolated AutoPilot Studio plugins.

use std::{panic::catch_unwind, slice};

pub const ABI_VERSION: u32 = 1;
pub const MAX_JSON_BYTES: usize = 256 * 1024;

/// Dispatches a UTF-8 operation and copies the JSON reply into the caller's buffer.
///
/// # Safety
/// The two input ranges must be readable for the supplied lengths. The output must
/// be writable for its supplied capacity and disjoint from both input ranges.
pub unsafe fn dispatch(
    operation: (*const u8, usize),
    payload: (*const u8, usize),
    output: (*mut u8, usize),
    handler: impl FnOnce(&str, &[u8]) -> Option<Vec<u8>> + std::panic::UnwindSafe,
) -> i32 {
    let (operation, name_len) = operation;
    let (payload, payload_len) = payload;
    let (output, capacity) = output;
    if operation.is_null()
        || payload.is_null()
        || output.is_null()
        || !(1..=64).contains(&name_len)
        || !(1..=MAX_JSON_BYTES).contains(&payload_len)
        || !(1..=MAX_JSON_BYTES).contains(&capacity)
    {
        return -1;
    }
    let name = unsafe { slice::from_raw_parts(operation, name_len) };
    let Ok(name) = std::str::from_utf8(name) else {
        return -1;
    };
    let input = unsafe { slice::from_raw_parts(payload, payload_len) };
    let Ok(Some(reply)) = catch_unwind(|| handler(name, input)) else {
        return -2;
    };
    if reply.is_empty() || reply.len() > capacity {
        return -3;
    }
    let target = unsafe { slice::from_raw_parts_mut(output, capacity) };
    target[..reply.len()].copy_from_slice(&reply);
    reply.len() as i32
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dispatch_bounds_results_and_catches_handler_failure() {
        let name = b"probe";
        let payload = b"{}";
        let mut output = [0; 4];
        let name_range = (name.as_ptr(), name.len());
        let payload_range = (payload.as_ptr(), payload.len());
        let target = (output.as_mut_ptr(), output.len());
        fn echo(op: &str, input: &[u8]) -> Option<Vec<u8>> {
            assert_eq!(op, "probe");
            Some(input.to_vec())
        }
        unsafe {
            assert_eq!(dispatch(name_range, payload_range, target, echo), 2);
            assert_eq!(dispatch(name_range, payload_range, target, |_, _| None), -2);
            assert_eq!(
                dispatch(name_range, payload_range, target, |_, _| Some(vec![0; 5])),
                -3
            );
            assert_eq!(
                dispatch((std::ptr::null(), 0), payload_range, target, echo),
                -1
            );
            assert_eq!(
                dispatch(([255].as_ptr(), 1), payload_range, target, echo),
                -1
            );
        }
        assert_eq!(&output[..2], payload);
    }
}
