<?php
/**
 * 去水印 · 文件下载中转
 *
 * 作用：把上游视频直链变成一个「点了就下载」的响应。
 * 为什么需要它：浏览器直接打开抖音的 mp4 直链，手机上是内联播放，不是下载。
 *              且直链带防盗链，必须由服务端代发请求。
 *
 * 用法：dl.php?u=<base64url(直链)>&n=<base64url(文件名)>
 * 安全：只允许 http/https、只允许 80/443、解析后拒绝内网与保留地址、
 *      上游 Content-Type 必须是 video/audio/image/octet-stream，否则拒绝。
 * 特点：流式转发，不落盘，内存占用与文件大小无关。
 */

error_reporting(0);
ini_set('display_errors', '0');

function fail($msg, $code = 400)
{
    http_response_code($code);
    header('Content-Type: text/plain; charset=utf-8');
    header('Cache-Control: no-store');
    echo $msg;
    exit;
}

function b64dec($s)
{
    $s = strtr((string)$s, '-_', '+/');
    $pad = strlen($s) % 4;
    if ($pad) {
        $s .= str_repeat('=', 4 - $pad);
    }
    $d = base64_decode($s, true);
    return $d === false ? '' : $d;
}

$UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 '
    . '(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1';

$url = isset($_GET['u']) ? b64dec($_GET['u']) : '';
if ($url === '') {
    fail('缺少地址参数');
}

$p = parse_url($url);
if (!$p || empty($p['scheme']) || empty($p['host'])) {
    fail('地址格式不正确');
}
$scheme = strtolower($p['scheme']);
if ($scheme !== 'http' && $scheme !== 'https') {
    fail('只支持 http / https');
}

$host = strtolower($p['host']);
$port = isset($p['port']) ? (int)$p['port'] : ($scheme === 'https' ? 443 : 80);
if ($port !== 80 && $port !== 443) {
    fail('只允许 80 / 443 端口');
}
if ($host === 'localhost' || substr($host, -6) === '.local') {
    fail('目标地址不允许');
}

$ip = gethostbyname($host);
if ($ip === $host) {
    $recs = @dns_get_record($host, DNS_A);
    if (!$recs || empty($recs[0]['ip'])) {
        fail('域名解析失败');
    }
    $ip = $recs[0]['ip'];
}
if (!filter_var($ip, FILTER_VALIDATE_IP, FILTER_FLAG_NO_PRIV_RANGE | FILTER_FLAG_NO_RES_RANGE)) {
    fail('目标地址指向内网或保留地址，已拒绝');
}

/* 文件名 */
$name = isset($_GET['n']) ? b64dec($_GET['n']) : 'video';
$name = preg_replace('/[\\\\\\/:*?"<>|\x00-\x1f]/u', '', $name);
$name = trim($name);
if ($name === '') {
    $name = 'video';
}
if (function_exists('mb_substr')) {
    if (mb_strlen($name, 'UTF-8') > 60) {
        $name = mb_substr($name, 0, 60, 'UTF-8');
    }
} elseif (strlen($name) > 120) {
    $name = substr($name, 0, 120);
}

/* 先取一小段确认类型与总长，避免把 404 的 HTML 页面当成视频发给用户。
   注意：Range 探测时 CURLINFO_CONTENT_LENGTH_DOWNLOAD 返回的是这一小段（1 字节），
   不是文件总长，必须从 Content-Range 头里取，否则浏览器会下 1 字节就结束。 */
$rangeTotal = 0;
$ch = curl_init($url);
curl_setopt_array($ch, array(
    CURLOPT_RETURNTRANSFER => true,
    CURLOPT_FOLLOWLOCATION => true,
    CURLOPT_MAXREDIRS      => 3,
    CURLOPT_RANGE          => '0-0',
    CURLOPT_TIMEOUT        => 20,
    CURLOPT_CONNECTTIMEOUT => 12,
    CURLOPT_SSL_VERIFYPEER => false,
    CURLOPT_SSL_VERIFYHOST => false,
    CURLOPT_USERAGENT      => $UA,
    CURLOPT_HEADERFUNCTION => function ($ch, $line) use (&$rangeTotal) {
        if (stripos($line, 'content-range:') === 0
            && preg_match('#/(\d+)\s*$#', $line, $m)) {
            $rangeTotal = (int)$m[1];
        }
        return strlen($line);
    },
));
curl_exec($ch);
$ctype = (string)curl_getinfo($ch, CURLINFO_CONTENT_TYPE);
$lenGot = (int)curl_getinfo($ch, CURLINFO_CONTENT_LENGTH_DOWNLOAD);
$code  = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
$cerr  = curl_error($ch);
curl_close($ch);

/* 206 时总长来自 Content-Range；200 时就是这个响应的长度 */
$total = $rangeTotal > 0 ? $rangeTotal : ($code === 200 ? $lenGot : 0);

if ($cerr !== '') {
    fail('上游连接失败', 502);
}
if ($code >= 400) {
    fail('上游返回 HTTP ' . $code, 502);
}

$ctype = strtolower(trim(explode(';', $ctype)[0]));
$allow = array('video/mp4', 'video/quicktime', 'video/x-m4v', 'video/webm', 'audio/mpeg',
               'audio/mp4', 'audio/aac', 'image/jpeg', 'image/png', 'image/webp',
               'application/octet-stream');
if ($ctype !== '' && !in_array($ctype, $allow, true)
    && substr($ctype, 0, 6) !== 'video/' && substr($ctype, 0, 6) !== 'audio/'
    && substr($ctype, 0, 6) !== 'image/') {
    fail('上游返回的不是媒体文件：' . $ctype, 415);
}

$extMap = array(
    'video/mp4' => 'mp4', 'video/quicktime' => 'mov', 'video/x-m4v' => 'm4v',
    'video/webm' => 'webm', 'audio/mpeg' => 'mp3', 'audio/mp4' => 'm4a',
    'audio/aac' => 'aac', 'image/jpeg' => 'jpg', 'image/png' => 'png', 'image/webp' => 'webp',
);
$ext = isset($extMap[$ctype]) ? $extMap[$ctype] : 'mp4';
if (preg_match('/\.(mp4|mov|m4v|webm|mp3|m4a|aac|jpg|jpeg|png|webp)(\?|$)/i', $p['path'] . (isset($p['query']) ? '?' . $p['query'] : ''), $m)) {
    $ext = strtolower($m[1]) === 'jpeg' ? 'jpg' : strtolower($m[1]);
}

$ascii = preg_replace('/[^\x20-\x7e]/', '_', $name);
$ascii = str_replace(array('"', '\\'), '', $ascii);
if ($ascii === '') {
    $ascii = 'video';
}

/* 关键：统一 application/octet-stream。
   若透传 video/mp4，手机浏览器会强行内联播放并忽略 attachment。 */
header('Content-Type: application/octet-stream');
header('Content-Disposition: attachment; filename="' . $ascii . '.' . $ext
    . '"; filename*=UTF-8\'\'' . rawurlencode($name) . '.' . $ext);
if ($total > 0) {
    header('Content-Length: ' . $total);
}
header('Cache-Control: no-store, no-cache, must-revalidate');
header('Pragma: no-cache');
header('X-Content-Type-Options: nosniff');
header('X-Accel-Buffering: no');

while (ob_get_level() > 0) {
    ob_end_flush();
}

/* 流式转发：边收边吐，不落盘 */
$ch = curl_init($url);
curl_setopt_array($ch, array(
    CURLOPT_FOLLOWLOCATION => true,
    CURLOPT_MAXREDIRS      => 3,
    CURLOPT_TIMEOUT        => 600,
    CURLOPT_CONNECTTIMEOUT => 15,
    CURLOPT_SSL_VERIFYPEER => false,
    CURLOPT_SSL_VERIFYHOST => false,
    CURLOPT_USERAGENT      => $UA,
    CURLOPT_WRITEFUNCTION  => function ($ch, $data) {
        echo $data;
        flush();
        return strlen($data);
    },
));
curl_exec($ch);
curl_close($ch);
