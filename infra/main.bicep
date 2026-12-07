targetScope = 'resourceGroup'

@description('Resource location')
param location string = resourceGroup().location

@description('Base name used to derive all resource names (e.g. copilotrep => aa-copilotrep, rb-copilotrep-report)')
@minLength(3)
@maxLength(20)
param baseName string = 'copilotrep'

@description('DEPRECATED: ignored. Each report defines its own period (weekly=D7, monthly=D180).')
@allowed([
  'D7'
  'D28'
  'D90'
  'D180'
])
param reportPeriod string = 'D28'

@description('Sender mailbox address for report email delivery (leave blank for dry-run/preview)')
param mailSender string = ''

@description('Shared fallback recipients (comma-separated). Used when a report has no recipients of its own.')
param mailRecipients string = ''

@description('Recipients of the weekly (last 7 days) report. Blank = use mailRecipients.')
param weeklyRecipients string = ''

@description('Recipients of the monthly (last 180 days) report. Blank = use mailRecipients.')
param monthlyRecipients string = ''

@description('DEPRECATED: ignored. Weekly report runs Mondays 08:00 UTC, monthly report runs on the 1st at 08:00 UTC.')
@allowed([
  'Week'
  'Day'
])
param scheduleFrequency string = 'Week'

var automationContributorRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'f353d9bd-d4a6-484e-a77a-8050b599b867')
var runbookTemplate = loadTextContent('../runbook/Run-CopilotUsageReport.py')
var publishRunbookScriptContent = loadTextContent('publish-runbook.ps1')
var publishRunbookScriptContentHash = base64(publishRunbookScriptContent)

var normalizedBaseName = toLower(replace(baseName, '_', '-'))
var automationAccountName = 'aa-${normalizedBaseName}'
var deploymentIdentityName = 'mi-${normalizedBaseName}-ds'

// One entry per report. Add a line here to create another runbook + variables + schedule.
var reports = [
  {
    key: 'weekly'
    period: 'D7'
    frequency: 'Week'
    recipients: weeklyRecipients
  }
  {
    key: 'monthly'
    period: 'D180'
    frequency: 'Month'
    recipients: monthlyRecipients
  }
]

// 1. Temporary Deployment Identity for publishing runbook and linking schedule
resource deploymentIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: deploymentIdentityName
  location: location
}

// 2. Azure Automation Account with System-Assigned Managed Identity
resource automationAccount 'Microsoft.Automation/automationAccounts@2023-11-01' = {
  name: automationAccountName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    sku: {
      name: 'Basic'
    }
    publicNetworkAccess: true
  }
}

// 3. Automation Python 3 Runbooks (one per report)
resource runbooks 'Microsoft.Automation/automationAccounts/runbooks@2024-10-23' = [for r in reports: {
  name: 'rb-${normalizedBaseName}-${r.key}'
  parent: automationAccount
  location: location
  properties: {
    description: 'Copilot adoption report (${r.key}, ${r.period}) dispatched via Graph API.'
    logActivityTrace: 0
    logProgress: true
    logVerbose: true
    runbookType: 'Python3'
    draft: {}
  }
}]

// 4. Automation Variables
resource periodVariables 'Microsoft.Automation/automationAccounts/variables@2024-10-23' = [for r in reports: {
  name: 'CopilotReport-${r.key}-Period'
  parent: automationAccount
  properties: {
    description: 'Reporting period for the ${r.key} report (D7, D28, D90, D180).'
    isEncrypted: false
    value: '"${r.period}"'
  }
}]

resource recipientVariables 'Microsoft.Automation/automationAccounts/variables@2024-10-23' = [for r in reports: {
  name: 'CopilotReport-${r.key}-Recipients'
  parent: automationAccount
  properties: {
    description: 'Comma-separated recipients of the ${r.key} report. Blank = fallback to CopilotReport-MailRecipients.'
    isEncrypted: false
    value: '"${r.recipients}"'
  }
}]

resource mailSenderVariable 'Microsoft.Automation/automationAccounts/variables@2024-10-23' = {
  name: 'CopilotReport-MailSender'
  parent: automationAccount
  properties: {
    description: 'Sender mailbox address for report email delivery (shared by all reports).'
    isEncrypted: false
    value: '"${mailSender}"'
  }
}

resource mailRecipientsVariable 'Microsoft.Automation/automationAccounts/variables@2024-10-23' = {
  name: 'CopilotReport-MailRecipients'
  parent: automationAccount
  properties: {
    description: 'Fallback recipients used when a report-specific recipients variable is blank.'
    isEncrypted: false
    value: '"${mailRecipients}"'
  }
}

// 5. Grant Automation Contributor to Deployment Identity scoped to the Automation Account
resource automationRoleForDeploymentScript 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(automationAccount.id, deploymentIdentity.name, 'automationContributor')
  scope: automationAccount
  properties: {
    roleDefinitionId: automationContributorRoleId
    principalId: deploymentIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// 6. Deployment Scripts to publish each Runbook and create its schedule
resource publishRunbookScripts 'Microsoft.Resources/deploymentScripts@2023-08-01' = [for (r, i) in reports: {
  name: 'ds-${normalizedBaseName}-publish-${r.key}'
  location: location
  kind: 'AzurePowerShell'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${deploymentIdentity.id}': {}
    }
  }
  properties: {
    azPowerShellVersion: '15.0'
    cleanupPreference: 'OnSuccess'
    retentionInterval: 'P1D'
    timeout: 'PT30M'
    forceUpdateTag: uniqueString(replace(runbookTemplate, '__REPORT_KEY__', r.key), publishRunbookScriptContentHash)
    environmentVariables: [
      {
        name: 'RG_NAME'
        value: resourceGroup().name
      }
      {
        name: 'AA_NAME'
        value: automationAccount.name
      }
      {
        name: 'RUNBOOK_NAME'
        value: runbooks[i].name
      }
      {
        name: 'SCHEDULE_NAME'
        value: 'sch-${normalizedBaseName}-${r.key}'
      }
      {
        name: 'SCHEDULE_FREQUENCY'
        value: r.frequency
      }
      {
        name: 'AUTOMATION_API_VERSION'
        value: '2024-10-23'
      }
      {
        name: 'RUNBOOK_CONTENT_B64'
        value: base64(replace(runbookTemplate, '__REPORT_KEY__', r.key))
      }
    ]
    scriptContent: publishRunbookScriptContent
  }
  dependsOn: [
    automationRoleForDeploymentScript
  ]
}]

output automationAccountResourceId string = automationAccount.id
output automationAccountName string = automationAccount.name
output automationPrincipalId string = automationAccount.identity.principalId
output runbookName string = runbooks[0].name
output scheduleName string = 'sch-${normalizedBaseName}-weekly'
output scheduleResourceId string = resourceId('Microsoft.Automation/automationAccounts/schedules', automationAccount.name, 'sch-${normalizedBaseName}-weekly')
output runbookNames array = [for (r, i) in reports: runbooks[i].name]
