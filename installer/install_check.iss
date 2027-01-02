[Code]
// 准备阶段尚未写入目标目录，旧版更新器也能获得这项保护。
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ProbeDir, Detail: String;
  Code: Integer;
begin
  Result := '';
  try
    // Inno 提取时保留未展开的 {app} 目录名，退出时清理临时目录。
    ExtractTemporaryFiles('{app}\*');
    ProbeDir := ExpandConstant('{tmp}\') + '{app}';
    if not Exec(ProbeDir + '\AutoQuill.exe', '--verify-install {#MyAppVersion}',
                ProbeDir, SW_HIDE, ewWaitUntilTerminated, Code) then
      Detail := Format('Windows %d: %s', [Code, SysErrorMessage(Code)])
    else if Code <> 0 then
      Detail := Format('Self-check exit code %d', [Code])
    else begin
      Log('AutoQuill preflight OK: {#MyAppVersion}');
      Exit;
    end;
  except
    Detail := GetExceptionMessage;
  end;
  Log('AutoQuill preflight failed: ' + Detail);
  Result := '新版程序未通过启动检查，安装已停止。原安装目录未改动。' + #13#10 +
            '请查看安装日志及 Windows 安全中心的保护历史记录。' + #13#10 + Detail;
end;
