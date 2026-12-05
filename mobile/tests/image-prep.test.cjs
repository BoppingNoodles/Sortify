const assert = require('node:assert/strict');
const { test } = require('node:test');
const { loadSource } = require('./load-source.cjs');

function loadImagePrep({ os = 'ios', dimensions = { width: 4032, height: 3024 }, savedUri = 'file:///tmp/resized.jpg', throwOnManipulate = false } = {}) {
  const deleted = [];
  const released = [];
  const resizeArgs = [];
  const saveArgs = [];

  class FakeContext {
    constructor(uri, kind = 'probe') {
      this.uri = uri;
      this.kind = kind;
    }
    resize(size) {
      resizeArgs.push(size);
      this.kind = 'resize';
      return this;
    }
    async renderAsync() {
      if (throwOnManipulate) throw new Error('manipulate failed');
      return {
        width: dimensions.width,
        height: dimensions.height,
        saveAsync: async (opts) => {
          saveArgs.push(opts);
          return { uri: savedUri };
        },
        release: () => released.push(`${this.kind}:image`),
      };
    }
    release() {
      released.push(`${this.kind}:context`);
    }
  }

  const mod = loadSource('src/services/imagePrep.js', {
    'react-native': { Platform: { OS: os } },
    'expo-file-system': {
      File: class {
        constructor(uri) { this.uri = uri; }
        delete() { deleted.push(this.uri); }
      },
    },
    'expo-image-manipulator': {
      SaveFormat: { JPEG: 'jpeg' },
      ImageManipulator: {
        manipulate: (uri) => new FakeContext(uri),
      },
    },
  });

  return { ...mod, deleted, released, resizeArgs, saveArgs };
}

test('resizes landscape photos by short edge >= 512px and releases resources', async () => {
  const { prepareImageForUpload, deleted, released, resizeArgs, saveArgs } = loadImagePrep({
    dimensions: { width: 4032, height: 3024 },
  });
  const result = await prepareImageForUpload('file:///photos/original.jpg');
  assert.equal(result.resized, true);
  assert.equal(result.uri, 'file:///tmp/resized.jpg');
  assert.deepEqual(JSON.parse(JSON.stringify(resizeArgs)), [{ height: 512 }]);
  assert.deepEqual(JSON.parse(JSON.stringify(saveArgs)), [{ format: 'jpeg', compress: 0.82 }]);
  assert.equal(released.length, 4);
  assert.deepEqual(deleted, []);
  result.cleanup();
  assert.deepEqual(deleted, ['file:///tmp/resized.jpg']);
});

test('resizes portrait photos by width so short edge stays >= 512px', async () => {
  const { prepareImageForUpload, resizeArgs } = loadImagePrep({
    dimensions: { width: 1080, height: 1920 },
  });
  const result = await prepareImageForUpload('file:///photos/portrait.jpg');
  assert.equal(result.resized, true);
  assert.deepEqual(JSON.parse(JSON.stringify(resizeArgs)), [{ width: 512 }]);
});

test('does not upscale photos whose short edge is already <= 512px', async () => {
  const { prepareImageForUpload, resizeArgs } = loadImagePrep({
    dimensions: { width: 512, height: 900 },
  });
  const result = await prepareImageForUpload('file:///photos/small.jpg');
  assert.equal(result.resized, false);
  assert.equal(result.uri, 'file:///photos/small.jpg');
  assert.deepEqual(resizeArgs, []);
});

test('skips resizing on web and falls back cleanly on manipulator errors', async () => {
  const web = loadImagePrep({ os: 'web' });
  const webRes = await web.prepareImageForUpload('blob:photo');
  assert.equal(webRes.resized, false);
  assert.equal(webRes.uri, 'blob:photo');

  const failing = loadImagePrep({ throwOnManipulate: true });
  const failRes = await failing.prepareImageForUpload('file:///photos/broken.jpg');
  assert.equal(failRes.resized, false);
  assert.equal(failRes.uri, 'file:///photos/broken.jpg');
});
