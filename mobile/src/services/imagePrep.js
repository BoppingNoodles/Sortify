import { File } from 'expo-file-system';
import { ImageManipulator, SaveFormat } from 'expo-image-manipulator';
import { Platform } from 'react-native';

export const DEFAULT_MIN_SHORT_EDGE = 512;
export const DEFAULT_UPLOAD_QUALITY = 0.82;

function discardTempUri(uri) {
  try {
    if (uri?.startsWith('file://')) new File(uri).delete();
  } catch (error) {
    console.warn('Could not delete temporary upload photo.', error);
  }
}

/**
 * Downscale a captured native photo so its short edge is at least minShortEdge
 * (without upscaling smaller photos) before multipart upload.
 */
export async function prepareImageForUpload(
  imageUri,
  { minShortEdge = DEFAULT_MIN_SHORT_EDGE, compress = DEFAULT_UPLOAD_QUALITY } = {},
) {
  const noop = () => {};
  if (!imageUri || typeof imageUri !== 'string' || Platform.OS === 'web') {
    return { uri: imageUri, resized: false, cleanup: noop };
  }

  let probeContext;
  let probedImage;
  let resizeContext;
  let resizedImage;
  let saved;

  try {
    probeContext = ImageManipulator.manipulate(imageUri);
    probedImage = await probeContext.renderAsync();
    const width = probedImage?.width;
    const height = probedImage?.height;

    if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
      return { uri: imageUri, resized: false, cleanup: noop };
    }

    if (Math.min(width, height) <= minShortEdge) {
      return { uri: imageUri, resized: false, cleanup: noop };
    }

    const size = width <= height ? { width: minShortEdge } : { height: minShortEdge };
    resizeContext = ImageManipulator.manipulate(imageUri);
    resizedImage = await resizeContext.resize(size).renderAsync();
    saved = await resizedImage.saveAsync({
      format: SaveFormat.JPEG,
      compress,
    });

    if (!saved?.uri || saved.uri === imageUri) {
      return { uri: imageUri, resized: false, cleanup: noop };
    }

    const tempUri = saved.uri;
    return {
      uri: tempUri,
      resized: true,
      cleanup: () => discardTempUri(tempUri),
    };
  } catch (error) {
    console.warn('Could not downscale photo before upload; using original.', error);
    if (saved?.uri && saved.uri !== imageUri) discardTempUri(saved.uri);
    return { uri: imageUri, resized: false, cleanup: noop };
  } finally {
    resizedImage?.release?.();
    resizeContext?.release?.();
    probedImage?.release?.();
    probeContext?.release?.();
  }
}
