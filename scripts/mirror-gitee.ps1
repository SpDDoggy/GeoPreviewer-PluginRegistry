#Requires -Version 7.4
[CmdletBinding()]
param([switch]$Publish,[switch]$Verify,[string]$State=(Join-Path $env:LOCALAPPDATA 'GeoPreviewer\RegistryMirror'))
$ErrorActionPreference='Stop'
$env:GIT_TERMINAL_PROMPT='0'
$env:GCM_INTERACTIVE='Never'
$git=Get-Command git.exe -CommandType Application | Select-Object -First 1 -ExpandProperty Source
$market='GPPlugins-official-GeoMarket'
$registry='GeoPreviewer-PluginRegistry'
$official=@{'geo.market'=$market;'geo.network'='GPPlugins-official-NetworkAnalysis';'geo.spatial'='GPPlugins-official-SpatialAnalysis'}
New-Item -ItemType Directory -Force $State|Out-Null
$lock=[IO.File]::Open((Join-Path $State 'sync.lock'),'OpenOrCreate','ReadWrite','None')
function Write-SyncLog([string]$Text){
    $line="$(Get-Date -Format o) $Text"
    Add-Content -LiteralPath "$State/mirror.log" -Value $line
    Write-Host $line
}
function Invoke-MirrorGit {
    & $git -c http.proxy= -c http.sslBackend=schannel @args
    if($LASTEXITCODE){throw "Git operation failed ($LASTEXITCODE)"}
}
function Invoke-MirrorAPI([string]$Path,[string]$Method="GET",$Data=$null,[string]$File=""){
    $params=@{Uri="https://gitee.com/api/v5/repos/springdoogy/$Path";Headers=$auth;Method=$Method
        TimeoutSec=900;MaximumRedirection=0;SkipHttpErrorCheck=$true}
    if($File){$params.Form=@{file=Get-Item -LiteralPath $File}}
    elseif($Data){$params.ContentType='application/json; charset=utf-8';$params.Body=($Data|ConvertTo-Json -Compress)}
    if($Method -eq "GET"){$params.MaximumRetryCount=2;$params.RetryIntervalSec=3}
    $reply=Invoke-WebRequest @params
    if($reply.StatusCode -eq 404 -and $Method -eq 'GET'){return $null}
    if($reply.StatusCode -ge 300){throw "Gitee $Method $Path HTTP $($reply.StatusCode)"}
    $reply.Content|ConvertFrom-Json
}
function Send-Main([string]$Repo){
    $dst="https://gitee.com/springdoogy/$Repo.git"
    [string[]]$opts=@(if(!$Publish){"--dry-run"})
    Invoke-MirrorGit -C "$State/$Repo.git" push @opts $dst 'refs/remotes/upstream/main:refs/heads/main'
    Write-SyncLog "$Repo $($heads[$Repo])"
}
function Read-Asset([string]$url,[string]$path,[string]$expected){
    if(!$Verify -and $expected -and (Test-Path -LiteralPath $path) -and (Get-FileHash -LiteralPath $path).Hash -eq $expected){return}
    for($attempt=1;$attempt -le 3;$attempt++){
        try{
            Invoke-WebRequest $url -OutFile "$path.pending" -TimeoutSec 360
            break
        }catch{
            if($attempt -eq 3){throw}
            Write-SyncLog "Retry $attempt $([IO.Path]::GetFileName($url))"
            Start-Sleep -Seconds (3*$attempt)
        }
    }
    if($expected -and (Get-FileHash -LiteralPath "$path.pending").Hash -ne $expected){throw "SHA256 mismatch: $url"}
    [IO.File]::Move("$path.pending",$path,$true)
}
function Sync-Release($item){
    $repo=$official[$item.id]
    if(!$repo -or !$item.official -or $item.repository -cne "https://github.com/SpDDoggy/$repo"){throw 'Unapproved official repository'}
    if($item.version -notmatch '^\d+(\.\d+){1,3}$' -or $item.sha256 -notmatch '^[0-9a-f]{64}$'){throw 'Invalid release'}
    $v="v$($item.version)"
    $file=($item.download -split '/')[-1]
    $base="$($item.repository)/releases/download/$v"
    if($item.download -cne "$base/$file" -or $file -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]*\.gpplugin$'){throw 'Invalid download URL'}
    $self=$repo -eq $market
    $dest=if($self){$market}else{$registry}
    $tag=if($self){$v}else{"$($item.id)-$v"}
    $dir=Join-Path $State "assets/$tag"
    New-Item -ItemType Directory -Force $dir|Out-Null
    $release=Invoke-MirrorAPI "$dest/releases/tags/$tag"
    $files=@{}
    if($release){
        foreach($asset in (Invoke-MirrorAPI "$dest/releases/$($release.id)/attach_files")){$files[$asset.name]=$asset.size}
    }
    $size=[long]$item.packageBytes
    $parts=if(!$self -and $size -gt 64MB){[int][math]::Ceiling($size/64MB)}else{1}
    $names=if($parts -gt 1){0..($parts-1)|ForEach-Object {"$file.part$($_.ToString('D3'))"}}else{$file}
    $required=@($names)
    if($self){$required+=@("release.json","SHA256SUMS")}
    $missing=@($required|Where-Object {!$files.ContainsKey($_)})
    $marker="$dir/verified.sha256"
    if(!$missing.Count -and !$Verify -and (Test-Path $marker) -and (Get-Content $marker) -eq $item.sha256){return}
    Read-Asset "$base/$file" "$dir/$file" $item.sha256
    if($size -and (Get-Item "$dir/$file").Length -ne $size){throw 'Unexpected package size'}
    if($self){
        Read-Asset "$base/release.json" "$dir/release.json" ''
        $m=Get-Content "$dir/release.json" -Raw|ConvertFrom-Json
        if($m.sha256 -ne $item.sha256 -or $m.version -ne $item.version -or $m.id -ne $item.id -or $m.package -ne $file){throw 'Release descriptor mismatch'}
        Read-Asset "$base/SHA256SUMS" "$dir/SHA256SUMS" ''
        if(!(Get-Content "$dir/SHA256SUMS" -Raw).Contains($item.sha256)){throw 'Invalid release checksums'}
    }elseif($parts -gt 1){
        $inputStream=[IO.File]::OpenRead("$dir/$file")
        try{
            foreach($name in $names){
                $bytes=[byte[]]::new([Math]::Min([long]64MB,$size-$inputStream.Position))
                $inputStream.ReadExactly($bytes)
                [IO.File]::WriteAllBytes("$dir/$name",$bytes)
            }
        }finally{$inputStream.Dispose()}
    }
    if(!$Publish){Write-SyncLog "Plan $tag missing=$($missing -join ',')";return}
    if(!$release){
        $body=if($self){"GeoMarket $($item.version)"}else{"$($item.name) $v`n$base/$file`nSHA256 $($item.sha256)"}
        $release=Invoke-MirrorAPI "$dest/releases" POST @{tag_name=$tag;name="$($item.name) $v";body=$body;target_commitish="main";prerelease=$false}
    }
    foreach($name in $required){
        $path="$dir/$name"
        if(!$files.ContainsKey($name)){
            $asset=Invoke-MirrorAPI "$dest/releases/$($release.id)/attach_files" POST $null $path
            if($asset.size -ne (Get-Item $path).Length){throw "Bad attachment size $name"}
        }
        $expected=(Get-FileHash -LiteralPath $path).Hash
        $checkFile=Join-Path $dir ([IO.Path]::GetRandomFileName())
        try{Read-Asset "https://gitee.com/springdoogy/$dest/releases/download/$tag/$name" $checkFile $expected}
        finally{if(Test-Path -LiteralPath $checkFile){Remove-Item -LiteralPath $checkFile}}
        Write-SyncLog "Verified $tag $name $expected"
    }
    Set-Content $marker $item.sha256
}
try{
    $creds=("protocol=https","host=gitee.com","username=oauth2","","" -join [char]10)|& $git credential fill
    $token=($creds|Where-Object {$_ -match '^password='}) -replace '^password=',''
    if(!$token){throw 'Gitee credentials not available'}
    $auth=@{Authorization="token $token"}
    $heads=@{}
    foreach($repo in $market,$registry){
        $folder="$State/$repo.git"
        if(!(Test-Path $folder)){Invoke-MirrorGit init --quiet --bare $folder}
        Invoke-MirrorGit -C $folder fetch --quiet --no-tags "https://github.com/SpDDoggy/$repo.git" 'refs/heads/main:refs/remotes/upstream/main' 'refs/tags/v*:refs/tags/v*'
        $heads[$repo]=Invoke-MirrorGit -C $folder rev-parse refs/remotes/upstream/main
    }
    $doc=Invoke-MirrorGit -C "$State/$registry.git" show 'refs/remotes/upstream/main:catalog/index.json'|Out-String|ConvertFrom-Json
    if($doc.schemaVersion -ne 1 -or !$doc.releases){throw 'Invalid catalog'}
    $plan=@($doc.releases|Where-Object {$_.official -and $official.ContainsKey($_.id) -and ($_.id -ne 'geo.market' -or [version]$_.version -ge [version]'1.2.1')})
    Send-Main $market
    foreach($item in $plan){
        if($item.id -eq 'geo.market'){
            $ref="refs/tags/v$($item.version)"
            [string[]]$opts=@(if(!$Publish){"--dry-run"})
            Invoke-MirrorGit -C "$State/$market.git" push @opts "https://gitee.com/springdoogy/$market.git" "$ref`:$ref"
        }
        Sync-Release $item
    }
    Send-Main $registry
    Write-SyncLog "OK publish=$($Publish.IsPresent) releases=$($plan.Count)"
}catch{
    Write-SyncLog ("Failed: "+$_.Exception.Message.Split([char]10)[0])
    exit 1
}finally{$lock.Dispose()}
