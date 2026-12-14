<#
.SYNOPSIS
    Assigns required Microsoft Graph Application Permissions to the Azure Automation Managed Identity using an Azure CLI Graph access token.

.DESCRIPTION
    Uses 'az account get-access-token --resource https://graph.microsoft.com' (no Microsoft.Graph PowerShell modules required)
    to grant 'Reports.Read.All', 'Mail.Send', 'User.Read.All', and 'Organization.Read.All' to the Managed Identity.

.PARAMETER Mi
    The Object (Principal) ID GUID of the Managed Identity.

.PARAMETER ResourceGroupName
    Optional Azure Resource Group name to auto-resolve the Automation Account Managed Identity.

.PARAMETER BaseName
    Base name used during deployment (default: copilotrep => aa-copilotrep).

.PARAMETER AccessToken
    Optional Microsoft Graph Bearer access token. If omitted, acquired automatically via 'az account get-access-token'.

.PARAMETER GraphAppPermissions
    Array of Microsoft Graph application permissions to assign.

.EXAMPLE
    ./scripts/Grant-GraphPermissions.ps1 -Mi "aaba6e6a-dfbf-4ef0-b301-85c4529ad643"

.EXAMPLE
    ./scripts/Grant-GraphPermissions.ps1 -ResourceGroupName "rg-copilot-report-weu-prod" -BaseName "copilotrep"
#>

param(
    [Parameter(Mandatory = $false)]
    [Alias('ManagedIdentityObjectId', 'PrincipalId')]
    [string]$Mi,

    [Parameter(Mandatory = $false)]
    [string]$ResourceGroupName,

    [Parameter(Mandatory = $false)]
    [string]$AutomationAccountName,

    [Parameter(Mandatory = $false)]
    [string]$BaseName = 'copilotrep',

    [Parameter(Mandatory = $false)]
    [string]$AccessToken,

    [Parameter(Mandatory = $false)]
    [string[]]$GraphAppPermissions = @(
        'Reports.Read.All',
        'Mail.Send',
        'User.Read.All',
        'Organization.Read.All'
    )
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($Mi)) {
    if (-not [string]::IsNullOrWhiteSpace($ResourceGroupName)) {
        if ([string]::IsNullOrWhiteSpace($AutomationAccountName)) {
            $AutomationAccountName = "aa-$($BaseName.ToLowerInvariant().Replace('_', '-'))"
        }
        Write-Host "Resolving Managed Identity for '$AutomationAccountName' in '$ResourceGroupName'..." -ForegroundColor Cyan
        $resolved = az resource show `
            --resource-group $ResourceGroupName `
            --name $AutomationAccountName `
            --resource-type 'Microsoft.Automation/automationAccounts' `
            --query 'identity.principalId' `
            -o tsv 2>$null
        if ($resolved -and $resolved.Trim() -match '^[0-9a-fA-F-]{36}$') {
            $Mi = $resolved.Trim()
            Write-Host "Resolved Managed Identity Principal ID: $Mi" -ForegroundColor Green
        }
    }
}

if ([string]::IsNullOrWhiteSpace($Mi)) {
    throw 'Managed Identity ID is required. Provide -Mi <PrincipalIdGuid> or pass -ResourceGroupName <Name>.'
}

$managedIdentityObjectId = $Mi.Trim()
if ($managedIdentityObjectId -notmatch '^[0-9a-fA-F-]{36}$') {
    throw "Invalid -Mi value ($managedIdentityObjectId). Provide a valid 36-character Managed Identity Principal (Object) ID GUID."
}

if ([string]::IsNullOrWhiteSpace($AccessToken)) {
    if (-not (Get-Command -Name 'az' -ErrorAction SilentlyContinue)) {
        throw "Azure CLI ('az') is not installed or not in PATH. Run in Azure Cloud Shell or pass -AccessToken."
    }
    Write-Host 'Acquiring Microsoft Graph access token via Azure CLI...' -ForegroundColor Cyan
    $AccessToken = (az account get-access-token --resource 'https://graph.microsoft.com' --query 'accessToken' -o tsv)
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($AccessToken)) {
        throw "Failed to acquire Microsoft Graph access token. Run 'az login' first or pass -AccessToken."
    }
    $AccessToken = $AccessToken.Trim()
}

$headers = @{
    Authorization  = "Bearer $AccessToken"
    'Content-Type' = 'application/json'
}

Write-Host "Target Managed Identity Principal ID: $managedIdentityObjectId" -ForegroundColor Cyan

# 1. Resolve Microsoft Graph Service Principal
$graphSpResponse = Invoke-RestMethod `
    -Method GET `
    -Uri "https://graph.microsoft.com/v1.0/servicePrincipals?`$filter=appId eq '00000003-0000-0000-c000-000000000000'" `
    -Headers $headers

$graphServicePrincipal = $graphSpResponse.value | Select-Object -First 1
if ($null -eq $graphServicePrincipal) {
    throw 'Microsoft Graph service principal not found in tenant.'
}

# 2. Verify Managed Identity Service Principal exists
$miServicePrincipal = Invoke-RestMethod `
    -Method GET `
    -Uri "https://graph.microsoft.com/v1.0/servicePrincipals/$managedIdentityObjectId" `
    -Headers $headers

Write-Host "Target Service Principal Name: $($miServicePrincipal.displayName)" -ForegroundColor Green

# 3. Fetch existing app role assignments
$existingResponse = Invoke-RestMethod `
    -Method GET `
    -Uri "https://graph.microsoft.com/v1.0/servicePrincipals/$managedIdentityObjectId/appRoleAssignments" `
    -Headers $headers
$existingAssignments = @($existingResponse.value)

$results = @()

foreach ($permission in $GraphAppPermissions) {
    $appRole = $graphServicePrincipal.appRoles |
        Where-Object { $_.value -eq $permission -and $_.allowedMemberTypes -contains 'Application' -and $_.isEnabled } |
        Select-Object -First 1

    if ($null -eq $appRole) {
        $results += [pscustomobject]@{
            Permission = $permission
            Status     = 'NotFound'
            AppRoleId  = ''
            Message    = 'App role not found on Microsoft Graph.'
        }
        continue
    }

    $alreadyAssigned = $existingAssignments |
        Where-Object {
            $_.resourceId -eq $graphServicePrincipal.id -and
            $_.appRoleId -eq $appRole.id
        } |
        Select-Object -First 1

    if ($null -ne $alreadyAssigned) {
        $results += [pscustomobject]@{
            Permission = $permission
            Status     = 'AlreadyAssigned'
            AppRoleId  = $appRole.id
            Message    = 'Permission is already assigned.'
        }
        continue
    }

    $body = @{
        principalId = $managedIdentityObjectId
        resourceId  = $graphServicePrincipal.id
        appRoleId   = $appRole.id
    } | ConvertTo-Json -Compress

    Invoke-RestMethod `
        -Method POST `
        -Uri "https://graph.microsoft.com/v1.0/servicePrincipals/$managedIdentityObjectId/appRoleAssignments" `
        -Headers $headers `
        -Body $body | Out-Null

    $results += [pscustomobject]@{
        Permission = $permission
        Status     = 'Assigned'
        AppRoleId  = $appRole.id
        Message    = 'Permission assigned successfully.'
    }
}

Write-Host ''
Write-Host 'Microsoft Graph Permission Assignment Summary:' -ForegroundColor Cyan
$results | Format-Table -AutoSize
Write-Host 'Note: Managed Identity tokens in Azure are cached. New permissions may take a few minutes to propagate.' -ForegroundColor Yellow
