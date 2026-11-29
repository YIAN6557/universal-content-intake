// UCI Chrome 接力：取嵌在别的网站里的 Vimeo 视频。
//
// 有些 Vimeo 视频只许在指定的网站里播放，并且会拦下自动程序（yt-dlp、无界面的 Chrome）。
// 这段脚本在用户自己正在用的 Chrome 里运行（例如 Claude in Chrome 的 javascript_tool），
// 跟用户自己点开播放一样，不绕过任何检查。
//
// 用法（同一个标签页里运行两次）：
//   1. 在嵌着视频的网页上运行：它跳到播放器页，Chrome 会带上这个网页作为来源。
//      一页里有几个播放器时，先设 window.UCI_EMBED_INDEX = n（从 0 数）再运行。
//   2. 播放器页加载好以后再运行一次：它把最高清的画面和声音打包成一个文件
//      uci-browser-<视频编号>.tar，放进 Chrome 的下载文件夹。只下载一个文件，
//      Chrome 就不会拦「一次下载多个文件」。
//   然后运行：bin/uci browser import <网页链接> --id <视频编号> --title "<标题>"
//
// 返回值是一段 JSON，里面不放任何带签名的链接。
// 最外层用了 await：运行它的工具要支持顶层 await（Claude in Chrome 的 javascript_tool 支持）。
await (async () => {
  const say = (value) => JSON.stringify(value);
  const config = window.playerConfig;

  if (!config) {
    const frames = [...document.querySelectorAll('iframe[src*="player.vimeo.com/video/"]')];
    if (!frames.length) {
      return say({ step: 'none', message: '这一页没有 Vimeo 播放器。' });
    }
    const pick = Number(window.UCI_EMBED_INDEX || 0);
    const frame = frames[pick];
    if (!frame) {
      return say({ step: 'none', embeds: frames.length, message: `这一页有 ${frames.length} 个播放器，没有第 ${pick} 个（从 0 数）。` });
    }
    const videoId = (frame.src.match(/\/video\/(\d+)/) || [])[1] || null;
    setTimeout(() => { location.href = frame.src; }, 50);
    return say({
      step: 'navigated',
      embeds: frames.length,
      picked: pick,
      video_id: videoId,
      message: '已跳到播放器页。等它加载好，在同一个标签页里再运行一次这段脚本。',
    });
  }

  const hls = config.request && config.request.files && config.request.files.hls;
  if (!hls || !hls.cdns || !Object.keys(hls.cdns).length) {
    return say({ step: 'error', message: '这个播放器没有给出 HLS 流，脚本取不了。' });
  }
  const masterUrl = (hls.cdns[hls.default_cdn] || Object.values(hls.cdns)[0]).url;

  const get = async (url, asText) => {
    const response = await fetch(url);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return asText ? response.text() : response.arrayBuffer();
  };
  const attributes = (text) => {
    const found = {};
    text.replace(/([A-Z0-9-]+)=("[^"]*"|[^,]*)/g, (_, key, value) => { found[key] = value.replace(/^"|"$/g, ''); });
    return found;
  };

  const master = (await get(masterUrl, true)).split('\n').map((line) => line.trim());
  const variants = [];
  master.forEach((line, index) => {
    if (!line.startsWith('#EXT-X-STREAM-INF:')) return;
    const found = attributes(line.slice('#EXT-X-STREAM-INF:'.length));
    const [width, height] = (found.RESOLUTION || '0x0').split('x').map(Number);
    variants.push({ width, height, bandwidth: Number(found.BANDWIDTH || 0), audio: found.AUDIO, uri: master[index + 1] });
  });
  if (!variants.length) {
    return say({ step: 'error', message: 'HLS 清单里没有画面流。' });
  }
  variants.sort((a, b) => b.height - a.height || b.bandwidth - a.bandwidth);
  const best = variants[0];
  const audios = master
    .filter((line) => line.startsWith('#EXT-X-MEDIA:'))
    .map((line) => attributes(line.slice('#EXT-X-MEDIA:'.length)))
    .filter((item) => item.TYPE === 'AUDIO' && item.URI && (!best.audio || item['GROUP-ID'] === best.audio));
  const audio = audios.find((item) => item.DEFAULT === 'YES') || audios[0] || null;

  const grab = async (uri) => {
    const playlistUrl = new URL(uri, masterUrl).href;
    const text = await get(playlistUrl, true);
    if (/#EXT-X-KEY:(?!METHOD=NONE)/.test(text)) throw new Error('这一路流是加密的，不能下载。');
    if (text.includes('BYTERANGE')) throw new Error('这一路流按字节范围分段，脚本还不支持。');
    const lines = text.split('\n').map((line) => line.trim());
    const map = lines.find((line) => line.startsWith('#EXT-X-MAP:'));
    const parts = [
      ...(map ? [attributes(map.slice('#EXT-X-MAP:'.length)).URI] : []),
      ...lines.filter((line) => line && !line.startsWith('#')),
    ];
    const buffers = [];
    for (const part of parts) buffers.push(await get(new URL(part, playlistUrl).href, false));
    return { blob: new Blob(buffers), fragmented: Boolean(map) };
  };

  let picture;
  let sound = null;
  try {
    picture = await grab(best.uri);
    if (audio) sound = await grab(audio.URI);
  } catch (error) {
    return say({ step: 'error', message: String(error && error.message || error) });
  }

  // A plain ustar archive: one download holds both streams.
  const tar = (entries) => {
    const encoder = new TextEncoder();
    const blocks = [];
    for (const { name, blob } of entries) {
      const header = new Uint8Array(512);
      const put = (text, offset) => header.set(encoder.encode(text), offset);
      put(name, 0);
      put('0000644\0', 100);
      put('0000000\0', 108);
      put('0000000\0', 116);
      put(blob.size.toString(8).padStart(11, '0') + '\0', 124);
      put(Math.floor(Date.now() / 1000).toString(8).padStart(11, '0') + '\0', 136);
      put('        ', 148);
      put('0', 156);
      put('ustar\0', 257);
      put('00', 263);
      const sum = header.reduce((total, byte) => total + byte, 0);
      put(sum.toString(8).padStart(6, '0') + '\0 ', 148);
      blocks.push(header, blob, new Uint8Array((512 - (blob.size % 512)) % 512));
    }
    blocks.push(new Uint8Array(1024));
    return new Blob(blocks, { type: 'application/x-tar' });
  };

  const videoId = String(config.video.id);
  const entries = [{ name: `video.${picture.fragmented ? 'mp4' : 'ts'}`, blob: picture.blob }];
  if (sound) entries.push({ name: `audio.${sound.fragmented ? 'm4a' : 'ts'}`, blob: sound.blob });
  const bundleName = `uci-browser-${videoId}.tar`;
  const link = document.createElement('a');
  link.href = URL.createObjectURL(tar(entries));
  link.download = bundleName;
  document.body.appendChild(link);
  link.click();
  setTimeout(() => { URL.revokeObjectURL(link.href); link.remove(); }, 120000);
  const owner = config.video.owner || {};
  return say({
    step: 'downloaded',
    video_id: videoId,
    title: config.video.title || null,
    author: owner.name || null,
    width: best.width,
    height: best.height,
    duration: config.video.duration || null,
    qualities: variants.map((item) => `${item.width}x${item.height}`),
    file: bundleName,
    streams: entries.map((item) => `${item.name} ${item.blob.size} bytes`),
    message: '已交给 Chrome 下载。下载完成后运行 bin/uci browser import。',
  });
})()
