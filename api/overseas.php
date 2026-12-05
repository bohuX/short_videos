<?php
/**
 * 海外平台解析与媒体流中转网关（桥接本机 127.0.0.1:8091 sv-overseas 容器）
 */

error_reporting(0);
ini_set('display_errors', '0');

$SIDECAR = 'http://127.0.0.1:8091';
$action = $_GET['action'] ?? 'parse';

function outJson($data, $status = 200)
{
    http_response_code($status);
    header('Access-Control-Allow-Origin: *');
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    echo json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}

if ($action === 'health') {
    $ch = curl_init($SIDECAR . '/health');
    curl_setopt_array($ch, [
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_CONNECTTIMEOUT => 3,
        CURLOPT_TIMEOUT        => 8,
    ]);
    $res = curl_exec($ch);
    $err = curl_error($ch);
    $code = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
    curl_close($ch);

    if ($res === false || $code >= 500) {
        outJson(['ok' => false, 'error' => $err ?: 'sidecar unavailable'], 502);
    }
    header('Access-Control-Allow-Origin: *');
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    echo $res;
    exit;
}

if ($action === 'media') {
    $id = (string)($_GET['id'] ?? '');
    if (!preg_match('/^[a-fA-F0-9]{12,64}$/', $id)) {
        http_response_code(400);
        header('Content-Type: text/plain; charset=utf-8');
        echo '无效的媒体参数';
        exit;
    }

    $q = [];
    if (isset($_GET['dl']) && $_GET['dl'] === '1') {
        $q['dl'] = '1';
    }
    if (isset($_GET['n']) && $_GET['n'] !== '') {
        $q['n'] = (string)$_GET['n'];
    }
    $target = $SIDECAR . '/media/' . $id . ($q ? ('?' . http_build_query($q)) : '');

    $reqHeaders = [];
    if (!empty($_SERVER['HTTP_RANGE'])) {
        $reqHeaders[] = 'Range: ' . $_SERVER['HTTP_RANGE'];
    }

    while (ob_get_level() > 0) {
        ob_end_flush();
    }

    $headersSent = false;
    $statusCode = 200;
    $passHeaders = [
        'content-type',
        'content-length',
        'content-range',
        'accept-ranges',
        'content-disposition',
        'cache-control',
    ];

    $ch = curl_init($target);
    curl_setopt_array($ch, [
        CURLOPT_CONNECTTIMEOUT => 10,
        CURLOPT_TIMEOUT        => 600,
        CURLOPT_HTTPHEADER     => $reqHeaders,
        CURLOPT_HEADERFUNCTION => function ($ch, $line) use (&$statusCode, &$headersSent, $passHeaders) {
            $trimmed = trim($line);
            if ($trimmed === '') {
                return strlen($line);
            }
            if (stripos($trimmed, 'HTTP/') === 0) {
                if (preg_match('/\s(\d{3})\b/', $trimmed, $m)) {
                    $statusCode = (int)$m[1];
                    http_response_code($statusCode);
                }
                return strlen($line);
            }
            $colon = strpos($trimmed, ':');
            if ($colon !== false) {
                $hName = strtolower(trim(substr($trimmed, 0, $colon)));
                if (in_array($hName, $passHeaders, true)) {
                    header($trimmed, true);
                }
            }
            return strlen($line);
        },
        CURLOPT_WRITEFUNCTION  => function ($ch, $data) use (&$headersSent) {
            $headersSent = true;
            echo $data;
            flush();
            return strlen($data);
        },
    ]);

    $ok = curl_exec($ch);
    $cerr = curl_error($ch);
    curl_close($ch);

    if ($ok === false && !$headersSent) {
        http_response_code(502);
        header('Content-Type: text/plain; charset=utf-8');
        echo '媒体转发失败: ' . ($cerr ?: 'sidecar unreachable');
    }
    exit;
}

// 默认：解析请求
$url = '';
if ($_SERVER['REQUEST_METHOD'] === 'GET') {
    $fullUrl = $_SERVER['REQUEST_URI'] ?? '';
    $pos = strpos($fullUrl, 'url=');
    if ($pos !== false) {
        $url = trim(urldecode(substr($fullUrl, $pos + 4)));
    }
}
if ($url === '' && isset($_REQUEST['url'])) {
    $url = trim((string)$_REQUEST['url']);
}

if ($url === '' || !preg_match('/^https?:\/\//i', $url)) {
    outJson(['code' => 400, 'msg' => '请输入有效的链接', 'data' => []]);
}

$rawHost = trim((string)($_SERVER['HTTP_HOST'] ?? '127.0.0.1'));
$hostOnly = preg_replace('/:\d+$/', '', $rawHost);
if (!preg_match('/^[A-Za-z0-9.\-\[\]]+$/', $hostOnly)) {
    $hostOnly = '127.0.0.1';
}

$ch = curl_init($SIDECAR . '/parse?url=' . urlencode($url) . '&host=' . urlencode($hostOnly));
curl_setopt_array($ch, [
    CURLOPT_RETURNTRANSFER => true,
    CURLOPT_CONNECTTIMEOUT => 5,
    CURLOPT_TIMEOUT        => 60,
]);
$res = curl_exec($ch);
$cerr = curl_error($ch);
$httpCode = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
curl_close($ch);

if ($res === false) {
    outJson(['code' => 500, 'msg' => '海外解析服务未响应，请检查 sv-overseas 容器（' . $cerr . '）', 'data' => []]);
}

$decoded = json_decode($res, true);
if (!is_array($decoded)) {
    outJson(['code' => 500, 'msg' => '海外解析服务返回格式异常 (HTTP ' . $httpCode . ')', 'data' => []]);
}

header('Access-Control-Allow-Origin: *');
header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');
echo $res;
