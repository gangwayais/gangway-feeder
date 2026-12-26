'use strict'

const { Feeder, DEFAULT_HOST } = require('./lib/feeder')

module.exports = function (app) {
  let feeder = null

  const plugin = {
    id: 'signalk-gangway-ais',
    name: 'Gangway AIS feeder',
    description: 'Shares the AIS sentences your boat receives with Gangway AIS, using your station key.',

    schema: {
      type: 'object',
      title: 'Gangway AIS feeder',
      description: 'Sends the AIS sentences this server receives over NMEA 0183 to Gangway AIS, every 30 seconds unless you change it below. Nothing is sent until you enter your station key.',
      required: ['key'],
      properties: {
        key: {
          type: 'string',
          title: 'Station key',
          description: 'From gangwayais.com/stations/feed-us/ after you accept the Station Agreement. Keep it to yourself.',
          default: ''
        },
        interval: {
          type: 'integer',
          title: 'Send every (seconds)',
          description: 'How often a batch goes out. 10 to 120 seconds.',
          minimum: 10,
          maximum: 120,
          default: 30
        },
        includeOwn: {
          type: 'boolean',
          title: 'Include my own vessel (AIVDO)',
          description: 'Off: only the vessels around you are sent. On: your own vessel is sent too.',
          default: false
        },
        includeOut: {
          type: 'boolean',
          title: 'Also forward sentences other plugins send out (nmea0183out)',
          description: 'Leave off unless another plugin produces AIS sentences you want to share.',
          default: false
        },
        advanced: {
          type: 'object',
          title: 'Advanced',
          properties: {
            host: {
              type: 'string',
              title: 'Intake host',
              description: 'Leave as it is unless Gangway AIS asks you to change it. A hostname, never an IP address.',
              default: DEFAULT_HOST
            }
          }
        }
      }
    },

    uiSchema: {
      'ui:order': ['key', 'interval', 'includeOwn', 'includeOut', 'advanced'],
      key: { 'ui:widget': 'password', 'ui:placeholder': 'gw followed by 32 characters' },
      interval: { 'ui:widget': 'updown' }
    },

    start (options, restartPlugin) {
      if (feeder) feeder.stop()
      feeder = new Feeder(app, options || {})
      if (!feeder.start()) feeder = null
    },

    stop () {
      if (feeder) feeder.stop()
      feeder = null
    }
  }

  // For tests: the running feeder, if any.
  Object.defineProperty(plugin, '_feeder', { get: () => feeder, enumerable: false })
  return plugin
}
