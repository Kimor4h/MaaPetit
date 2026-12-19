//! Apply the shared small UID mask to native MaaFramework error screenshots.
use std::io::Cursor;

use image::{DynamicImage, ImageFormat, Rgba};
use serde::Deserialize;

mod geometry;

#[derive(Deserialize)]
struct Policy {
    reference_size: [u32; 2],
    uid_roi: [u32; 4],
}

/// Physical client pixels shared by the desktop cover and diagnostic redaction.
pub fn uid_mask_bounds(width: u32, height: u32) -> Result<[u32; 4], String> {
    static POLICY: std::sync::LazyLock<Result<Policy, String>> = std::sync::LazyLock::new(|| {
        serde_json::from_str(include_str!(
            "../../../../../resource/data/diagnostic_images.json"
        ))
        .map_err(|error| error.to_string())
    });
    let policy = POLICY.as_ref().map_err(Clone::clone)?;
    Ok(geometry::uid_bounds(
        width,
        height,
        policy.reference_size,
        policy.uid_roi,
    ))
}

pub fn sanitize_png(bytes: &[u8]) -> Result<Vec<u8>, String> {
    let mut image = image::load_from_memory_with_format(bytes, ImageFormat::Png)
        .map_err(|error| error.to_string())?
        .to_rgba8();
    let (width, height) = image.dimensions();
    // The native path has no full-frame flag. Skip images outside game frame bounds.
    if !geometry::is_game_frame(width, height) {
        return Ok(bytes.to_vec());
    }
    let [left, top, right, bottom] = uid_mask_bounds(width, height)?;
    for py in top..bottom {
        for px in left..right {
            image.put_pixel(px, py, Rgba([0, 0, 0, 255]));
        }
    }
    let mut encoded = Cursor::new(Vec::new());
    DynamicImage::ImageRgba8(image)
        .write_to(&mut encoded, ImageFormat::Png)
        .map_err(|error| error.to_string())?;
    Ok(encoded.into_inner())
}
