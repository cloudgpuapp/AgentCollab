// The order API on Azure Container Apps: the image the sandbox builds and tests, run as a Functions container app.
//
// sandbox/test_deployment.py checks this file in the sandbox: it compiles without a warning, and its port, probe
// path and settings match the container that ran there. Whether a deployment goes through (quota, permissions,
// network, the image being in the registry) only Azure can tell: `az deployment group what-if` is the next step.

@description('Azure region.')
param location string = resourceGroup().location

@description('Name of the container app.')
@minLength(2)
@maxLength(32)
param name string = 'orders'

@description('The image to run, exactly as the build pushed it: <registry>/<repository>@sha256:<digest> or :<tag>.')
param image string

@description('Login server of the container registry that holds the image, for example myregistry.azurecr.io.')
param registryServer string

@description('Name of the Container Apps environment to run in (same resource group).')
param environmentName string

@description('Name of the user-assigned identity that pulls the image and reads the secrets (same resource group).')
param identityName string

@description('Name of the Key Vault holding orders-cosmos-key, orders-storage-connection and orders-redis-url.')
param keyVaultName string

@description('Endpoint of the Cosmos DB account, for example https://myaccount.documents.azure.com:443/.')
param cosmosEndpoint string

@description('false: reachable only from inside the environment\'s network. true: a public HTTPS endpoint.')
param publicIngress bool = false

@description('Replicas when idle. 0 lets the app scale to zero.')
@minValue(0)
param minReplicas int = 0

@description('Most replicas under load.')
@minValue(1)
param maxReplicas int = 5

var port = 80 // the Functions host listens here inside the container
var vault = 'https://${keyVaultName}${environment().suffixes.keyvaultDns}/secrets'

resource containerEnvironment 'Microsoft.App/managedEnvironments@2026-01-01' existing = {
  name: environmentName
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: identityName
}

resource app 'Microsoft.App/containerApps@2026-01-01' = {
  name: name
  location: location
  kind: 'functionapp' // Functions on Container Apps: scaling follows the function triggers
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  properties: {
    environmentId: containerEnvironment.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: publicIngress
        targetPort: port
        transport: 'auto'
        allowInsecure: false
      }
      registries: [
        {
          server: registryServer
          identity: identity.id
        }
      ]
      secrets: [
        {
          name: 'cosmos-key'
          keyVaultUrl: '${vault}/orders-cosmos-key'
          identity: identity.id
        }
        {
          name: 'storage-connection'
          keyVaultUrl: '${vault}/orders-storage-connection'
          identity: identity.id
        }
        {
          name: 'redis-url'
          keyVaultUrl: '${vault}/orders-redis-url'
          identity: identity.id
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'orders'
          image: image
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            {
              name: 'COSMOS_ENDPOINT'
              value: cosmosEndpoint
            }
            {
              name: 'COSMOS_KEY'
              secretRef: 'cosmos-key'
            }
            {
              name: 'AZURE_STORAGE_CONNECTION_STRING'
              secretRef: 'storage-connection'
            }
            {
              name: 'AzureWebJobsStorage'
              secretRef: 'storage-connection'
            }
            {
              name: 'REDIS_URL'
              secretRef: 'redis-url'
            }
          ]
          probes: [
            {
              type: 'Startup'
              httpGet: {
                path: '/api/health'
                port: port
              }
              periodSeconds: 10
              failureThreshold: 10
            }
            {
              type: 'Liveness'
              httpGet: {
                path: '/api/health'
                port: port
              }
              periodSeconds: 30
            }
          ]
        }
      ]
      scale: {
        minReplicas: minReplicas
        maxReplicas: maxReplicas
      }
    }
  }
}

@description('Host name of the app: inside the environment unless publicIngress is true.')
output fqdn string = app.properties.configuration.ingress.fqdn
