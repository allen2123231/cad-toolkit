param(
 [Parameter(Mandatory=$true)][string]$PrivateKeyPath,
 [Parameter(Mandatory=$true)][string]$KeyId,
 [string]$Manifest='dist/release-manifest.json',
 [string]$Policy='installer/update-policy.json',
 [string]$Output='dist/release-manifest.sig'
)
$ErrorActionPreference='Stop'
$trust=Get-Content -LiteralPath $Policy -Raw | ConvertFrom-Json
$public=$trust.ManifestKeys.PSObject.Properties[$KeyId]
if($null -eq $public){throw 'Signing key is not embedded in update-policy.json'}
$signer=[System.Security.Cryptography.ECDsa]::Create()
$verifier=[System.Security.Cryptography.ECDsa]::Create()
try {
 $signer.ImportFromPem([IO.File]::ReadAllText((Resolve-Path -LiteralPath $PrivateKeyPath)))
 $verifier.ImportFromPem([string]$public.Value)
 if($signer.KeySize -ne 256 -or $verifier.KeySize -ne 256){throw 'P-256 keys are required'}
 $bytes=[IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $Manifest))
 $signature=$signer.SignData($bytes,[System.Security.Cryptography.HashAlgorithmName]::SHA256,[System.Security.Cryptography.DSASignatureFormat]::IeeeP1363FixedFieldConcatenation)
 if(-not $verifier.VerifyData($bytes,$signature,[System.Security.Cryptography.HashAlgorithmName]::SHA256,[System.Security.Cryptography.DSASignatureFormat]::IeeeP1363FixedFieldConcatenation)){throw 'Private key does not match embedded public key'}
 $envelope=@{algorithm='ECDSA-P256-SHA256';key_id=$KeyId;signature=[Convert]::ToBase64String($signature)} | ConvertTo-Json
 [IO.File]::WriteAllText([IO.Path]::GetFullPath($Output),$envelope,[Text.UTF8Encoding]::new($false))
 Write-Output 'Manifest signed and verified against embedded trust policy.'
} finally {$signer.Dispose();$verifier.Dispose()}
