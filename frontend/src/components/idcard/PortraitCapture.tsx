import { useEffect, useRef, useState } from 'react';
import { Camera, RefreshCw, X } from '../ui/icons';
import './portraitCapture.css';

type Props = {
  /** Current saved photo URL (for displaying existing saved photo before replacement). */
  existingUrl?: string | null;
  /** Custom preview node when showing a protected saved image via StudentPhoto. */
  renderPreview?: (localUrl: string) => React.ReactNode;
  label?: string;
  helperText?: string;
  disabled?: boolean;
  /** Called with the cropped upright JPEG blob and its temporary preview URL (or null when cleared). */
  onChange: (blob: Blob | null, previewUrl: string) => void;
  /** Called on validation/camera errors. */
  onError?: (message: string) => void;
  required?: boolean;
  hasExisting?: boolean;
};

const MAX_BYTES = 900_000;
const OUT_WIDTH = 600;
const OUT_HEIGHT = 800; // 3:4 portrait ID card ratio

/** Load an image file/blob into an HTMLImageElement, respecting browser orientation. */
function loadImage(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('Could not open that image.'));
    img.src = src;
  });
}

/** Render a 3:4 cropped JPEG blob from the loaded image using zoom and normalized offsets. */
async function renderCropBlob(
  img: HTMLImageElement,
  zoom: number,
  offsetX: number,
  offsetY: number,
): Promise<Blob> {
  const natW = img.naturalWidth || img.width;
  const natH = img.naturalHeight || img.height;
  const targetRatio = OUT_WIDTH / OUT_HEIGHT;

  // Base crop covers the entire 3:4 frame from the center.
  let baseW = natW;
  let baseH = natW / targetRatio;
  if (baseH > natH) {
    baseH = natH;
    baseW = natH * targetRatio;
  }

  const cropW = baseW / zoom;
  const cropH = baseH / zoom;
  const maxShiftX = Math.max(0, (natW - cropW) / 2);
  const maxShiftY = Math.max(0, (natH - cropH) / 2);

  const sx = Math.max(0, Math.min(natW - cropW, (natW - cropW) / 2 + offsetX * maxShiftX));
  const sy = Math.max(0, Math.min(natH - cropH, (natH - cropH) / 2 + offsetY * maxShiftY));

  const canvas = document.createElement('canvas');
  canvas.width = OUT_WIDTH;
  canvas.height = OUT_HEIGHT;
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('Canvas unavailable in this browser.');
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, OUT_WIDTH, OUT_HEIGHT);
  ctx.drawImage(img, sx, sy, cropW, cropH, 0, 0, OUT_WIDTH, OUT_HEIGHT);

  const attempt = (quality: number): Promise<Blob> =>
    new Promise((resolve, reject) => {
      canvas.toBlob(
        (blob) => {
          if (!blob) return reject(new Error('Could not process photo.'));
          if (blob.size <= MAX_BYTES || quality <= 0.45) resolve(blob);
          else resolve(attempt(quality - 0.15));
        },
        'image/jpeg',
        quality,
      );
    });

  return attempt(0.86);
}

/**
 * Reusable camera + gallery portrait capture with preview, retake/replacement,
 * and 3:4 portrait crop for both student and teacher ID cards.
 *
 * Works cleanly across Android Capacitor WebView, mobile browsers, and desktop
 * browsers (live webcam modal with graceful fallback to file upload if denied
 * or unsupported).
 */
export function PortraitCapture({
  existingUrl,
  renderPreview,
  label = 'ID card photo',
  helperText = 'Plain background, face straight to the camera.',
  disabled = false,
  onChange,
  onError,
  required = false,
  hasExisting = false,
}: Props) {
  const cameraInputRef = useRef<HTMLInputElement | null>(null);
  const galleryInputRef = useRef<HTMLInputElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const streamRef = useRef<MediaStream | null>(null);

  const [sourceUrl, setSourceUrl] = useState('');
  const [sourceImg, setSourceImg] = useState<HTMLImageElement | null>(null);
  const [previewUrl, setPreviewUrl] = useState('');
  const [zoom, setZoom] = useState(1);
  const [offsetX, setOffsetX] = useState(0);
  const [offsetY, setOffsetY] = useState(0);
  const [cropping, setCropping] = useState(false);
  const [busy, setBusy] = useState(false);
  const [cameraOpen, setCameraOpen] = useState(false);
  const [cameraError, setCameraError] = useState('');
  const [localError, setLocalError] = useState('');

  // Clean up object URLs and media streams on unmount.
  useEffect(() => {
    return () => {
      if (sourceUrl) URL.revokeObjectURL(sourceUrl);
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      if (streamRef.current) {
        streamRef.current.getTracks().forEach((t) => t.stop());
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const reportError = (msg: string) => {
    setLocalError(msg);
    onError?.(msg);
  };

  const stopStream = () => {
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => t.stop());
      streamRef.current = null;
    }
    setCameraOpen(false);
  };

  const applyCropFromImage = async (
    img: HTMLImageElement,
    z: number,
    ox: number,
    oy: number,
  ) => {
    const blob = await renderCropBlob(img, z, ox, oy);
    const nextUrl = URL.createObjectURL(blob);
    setPreviewUrl((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return nextUrl;
    });
    onChange(blob, nextUrl);
  };

  const acceptRawFile = async (file: File | Blob | undefined) => {
    if (!file) return;
    if (file instanceof File && file.size > 12 * 1024 * 1024) {
      reportError('That photo is too large (max 12 MB). Choose a smaller photo.');
      return;
    }
    setLocalError('');
    setCameraError('');
    setBusy(true);
    try {
      const nextSource = URL.createObjectURL(file);
      const img = await loadImage(nextSource);
      setSourceUrl((prev) => {
        if (prev) URL.revokeObjectURL(prev);
        return nextSource;
      });
      setSourceImg(img);
      setZoom(1);
      setOffsetX(0);
      setOffsetY(0);
      await applyCropFromImage(img, 1, 0, 0);
      setCropping(true);
    } catch {
      reportError('That photo could not be opened. Take it again or upload a JPG, PNG, or WebP.');
    } finally {
      setBusy(false);
    }
  };

  const openCamera = async () => {
    if (disabled || busy) return;
    setLocalError('');
    setCameraError('');

    // Prefer native camera capture on touch/mobile devices where capture="environment"
    // launches the OS camera directly and avoids WebView permission quirks.
    const isMobile =
      typeof navigator !== 'undefined' &&
      /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent);
    if (isMobile || !navigator.mediaDevices?.getUserMedia) {
      cameraInputRef.current?.click();
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: 'user' }, width: { ideal: 1280 }, height: { ideal: 960 } },
        audio: false,
      });
      streamRef.current = stream;
      setCameraOpen(true);
      requestAnimationFrame(() => {
        if (videoRef.current) {
          videoRef.current.srcObject = stream;
          void videoRef.current.play().catch(() => undefined);
        }
      });
    } catch (err) {
      const name = err instanceof DOMException ? err.name : '';
      const msg =
        name === 'NotAllowedError' || name === 'PermissionDeniedError'
          ? 'Camera permission was denied. Allow camera access in your browser settings, or use Upload Photo.'
          : 'Camera is not available on this device. Use Upload Photo instead.';
      setCameraError(msg);
      reportError(msg);
    }
  };

  const snapWebcam = async () => {
    const video = videoRef.current;
    if (!video || !video.videoWidth || !video.videoHeight) {
      reportError('Camera is still starting. Wait a moment and try again.');
      return;
    }
    const canvas = document.createElement('canvas');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
    stopStream();
    await new Promise<void>((resolve) => {
      canvas.toBlob(
        (blob) => {
          if (blob) void acceptRawFile(blob);
          resolve();
        },
        'image/jpeg',
        0.92,
      );
    });
  };

  const updateCrop = async (z: number, ox: number, oy: number) => {
    setZoom(z);
    setOffsetX(ox);
    setOffsetY(oy);
    if (!sourceImg) return;
    try {
      await applyCropFromImage(sourceImg, z, ox, oy);
    } catch {
      reportError('Could not update crop. Try another photo.');
    }
  };

  const hasPhoto = Boolean(previewUrl || existingUrl || hasExisting);
  const effectiveDisabled = disabled || busy;

  return (
    <div className="pc-wrap">
      <div className="tp-photo-block">
        {renderPreview ? (
          renderPreview(previewUrl)
        ) : previewUrl || existingUrl ? (
          <img
            src={previewUrl || existingUrl || ''}
            alt={`${label} preview`}
            className="tp-photo pc-preview-img"
            style={{ width: 96, height: 128 }}
          />
        ) : (
          <span
            className="tp-photo tp-photo-empty"
            style={{ width: 96, height: 128 }}
            aria-label="No photo selected"
          >
            <Camera width={26} height={26} />
          </span>
        )}

        <div className="tp-photo-actions">
          <b>
            {label}
            {required && !hasPhoto ? ' *' : ''}
          </b>
          <small>{helperText}</small>
          <div className="pc-btn-row">
            <button
              type="button"
              className="tp-btn tp-btn-primary"
              disabled={effectiveDisabled}
              onClick={() => void openCamera()}
            >
              <Camera width={16} height={16} />
              <span>{busy ? 'Preparing...' : hasPhoto ? 'Retake / Take Photo' : 'Take Photo'}</span>
            </button>

            <button
              type="button"
              className="tp-btn"
              disabled={effectiveDisabled}
              onClick={() => galleryInputRef.current?.click()}
            >
              <span>{hasPhoto ? 'Replace Photo' : 'Upload Photo'}</span>
            </button>
          </div>

          {sourceImg && (
            <button
              type="button"
              className="tp-link-btn pc-crop-toggle"
              onClick={() => setCropping((v) => !v)}
            >
              {cropping ? 'Hide crop' : 'Adjust crop'}
            </button>
          )}

          {/* Hidden native inputs: camera (rear/environment preferred) and gallery */}
          <input
            ref={cameraInputRef}
            type="file"
            accept="image/*"
            capture="environment"
            className="pc-hidden-input"
            aria-label="Take photo with camera"
            disabled={effectiveDisabled}
            onChange={(e) => {
              void acceptRawFile(e.target.files?.[0]);
              e.target.value = '';
            }}
          />
          <input
            ref={galleryInputRef}
            type="file"
            accept="image/jpeg,image/png,image/webp"
            className="pc-hidden-input"
            aria-label="Upload photo from gallery"
            disabled={effectiveDisabled}
            onChange={(e) => {
              void acceptRawFile(e.target.files?.[0]);
              e.target.value = '';
            }}
          />
        </div>
      </div>

      {cropping && sourceImg && (
        <div className="pc-crop-panel" aria-label="Portrait crop controls">
          <div className="pc-crop-head">
            <b>Portrait crop (3:4)</b>
            <button
              type="button"
              className="tp-btn tp-btn-sm"
              onClick={() => void updateCrop(1, 0, 0)}
            >
              <RefreshCw width={14} height={14} /> Reset
            </button>
          </div>
          <label className="pc-slider">
            <span>Zoom ({zoom.toFixed(1)}x)</span>
            <input
              type="range"
              min="1"
              max="2.5"
              step="0.05"
              value={zoom}
              onChange={(e) => void updateCrop(Number(e.target.value), offsetX, offsetY)}
            />
          </label>
          <div className="tp-row">
            <label className="pc-slider">
              <span>Left / Right</span>
              <input
                type="range"
                min="-1"
                max="1"
                step="0.05"
                value={offsetX}
                onChange={(e) => void updateCrop(zoom, Number(e.target.value), offsetY)}
              />
            </label>
            <label className="pc-slider">
              <span>Up / Down</span>
              <input
                type="range"
                min="-1"
                max="1"
                step="0.05"
                value={offsetY}
                onChange={(e) => void updateCrop(zoom, offsetX, Number(e.target.value))}
              />
            </label>
          </div>
          <div className="pc-crop-actions">
            <button
              type="button"
              className="tp-btn tp-btn-primary tp-btn-sm"
              onClick={() => setCropping(false)}
            >
              Use this photo
            </button>
          </div>
        </div>
      )}

      {(cameraError || localError) && (
        <p className="tp-error" role="alert">
          {cameraError || localError}
        </p>
      )}

      {cameraOpen && (
        <div className="pc-cam-backdrop" role="dialog" aria-modal="true" aria-label="Camera capture">
          <div className="pc-cam-modal">
            <div className="pc-cam-head">
              <b>Take portrait photo</b>
              <button
                type="button"
                className="tp-btn tp-btn-sm"
                onClick={stopStream}
                aria-label="Close camera"
              >
                <X width={16} height={16} />
              </button>
            </div>
            <video ref={videoRef} playsInline muted className="pc-cam-video" />
            <div className="pc-cam-actions">
              <button type="button" className="tp-btn" onClick={stopStream}>
                Cancel
              </button>
              <button
                type="button"
                className="tp-btn tp-btn-primary"
                onClick={() => void snapWebcam()}
              >
                <Camera width={16} height={16} /> Capture
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
